"""The OAuth client side of remote MCP servers, as the MCP specification has it.

Find the authorization server from the MCP server, register Codee there, send
the person to it with PKCE, and exchange or renew the tokens. No storage here,
see :mod:`codee.lib.custom_mcp`.

Every address after the first comes from the other side, so redirects are not
followed, and an MCP server on HTTPS cannot send Codee to an HTTP one.
"""
import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit

import requests

TIMEOUT = 15
# For a server that gives no lifetime.
DEFAULT_LIFETIME = 3600
# The ways a client can authenticate, the one Codee prefers first.
CLIENT_AUTH = ("none", "client_secret_post", "client_secret_basic")
# RFC 6749, 7591 and 8707.
ERRORS = (
    "access_denied", "invalid_client", "invalid_client_metadata",
    "invalid_grant", "invalid_redirect_uri", "invalid_request", "invalid_scope",
    "invalid_target", "server_error", "temporarily_unavailable",
    "unauthorized_client", "unsupported_grant_type",
    "unsupported_response_type")
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "codee", "version": "1"}}}


class McpAuthError(Exception):
    """Why Codee has no access to a server. The text is for the user."""


class McpAuthRefused(McpAuthError):
    """The server refused the sign-in itself, so a retry does not help."""


@dataclass(frozen=True)
class AuthServer:
    issuer: str
    authorize_url: str
    token_url: str
    register_url: str
    resource: str
    scope: str
    client_auth: str
    sends_issuer: bool


def host_of(url: str) -> str:
    return urlsplit(url).netloc


def _request(method: str, url: str, **options) -> requests.Response:
    try:
        return requests.request(method, url, timeout=TIMEOUT,
                                allow_redirects=False, **options)
    except requests.RequestException as exc:
        # Only the kind of the error: its text can hold the full request.
        raise McpAuthError(f"Codee cannot reach {host_of(url)} "
                           f"({type(exc).__name__}).") from None


def discover(server_url: str) -> AuthServer:
    """The authorization server that ``server_url`` names."""
    # Here, because each agent run imports this module and does not need them.
    from mcp.client.auth import utils
    from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
    from mcp.shared.auth_utils import (
        check_resource_allowed, resource_url_from_server_url)

    def metadata(url: str, model):
        response = _request("GET", url, headers={"Accept": "application/json"})
        if response.status_code >= 500:
            raise McpAuthError(f"{host_of(url)} answered with HTTP "
                               f"{response.status_code}. Try again later.")
        try:
            return (model.model_validate_json(response.content)
                    if response.status_code == 200 else None)
        except ValueError:
            return None

    # The answer to a request with no token says where the metadata is.
    with _request("POST", server_url, json=INITIALIZE, stream=True, headers={
            "Accept": "application/json, text/event-stream"}) as challenge:
        named = utils.extract_field_from_www_auth(challenge, "resource_metadata")
        scope = utils.extract_scope_from_www_auth(challenge)

    resource_url = resource_url_from_server_url(server_url)
    protected = issuer = None
    for url in utils.build_protected_resource_metadata_discovery_urls(
            named, server_url):
        _check_scheme(server_url, url)
        protected = metadata(url, ProtectedResourceMetadata)
        if protected:
            named_resource = str(protected.resource)
            if not check_resource_allowed(resource_url, named_resource):
                raise McpAuthError(f"The sign-in data of {host_of(server_url)} "
                                   f"is for another server: {named_resource}")
            resource_url = named_resource
            issuer = str(protected.authorization_servers[0])
            break

    expected = issuer or "{0.scheme}://{0.netloc}".format(urlsplit(server_url))
    for url in utils.build_oauth_authorization_server_metadata_discovery_urls(
            issuer, server_url):
        _check_scheme(server_url, url)
        found = metadata(url, OAuthMetadata)
        if found:
            break
    else:
        raise McpAuthError(f"No OAuth found at {host_of(server_url)}. Select "
                           "Header / API key or None.")
    if not utils.issuers_match(str(found.issuer), expected):
        raise McpAuthError(f"The sign-in server says it is {found.issuer}, "
                           f"but Codee expected {expected}.")
    if not found.registration_endpoint:
        raise McpAuthError(f"{host_of(expected)} does not let Codee register "
                           "itself. Use Header / API key.")
    if (found.code_challenge_methods_supported is not None
            and "S256" not in found.code_challenge_methods_supported):
        raise McpAuthError(f"{host_of(expected)} does not support PKCE (S256).")
    # The default of RFC 8414 when the server lists none.
    offered = (found.token_endpoint_auth_methods_supported
               or ["client_secret_basic"])
    client_auth = next((way for way in CLIENT_AUTH if way in offered), None)
    if client_auth is None:
        raise McpAuthError(f"{host_of(expected)} has no way to sign a client in "
                           "that Codee supports.")
    for url in (found.authorization_endpoint, found.token_endpoint,
                found.registration_endpoint):
        _check_scheme(server_url, str(url))
    return AuthServer(
        issuer=str(found.issuer),
        authorize_url=str(found.authorization_endpoint),
        token_url=str(found.token_endpoint),
        register_url=str(found.registration_endpoint),
        resource=resource_url,
        scope=utils.get_client_metadata_scopes(
            scope, protected, found,
            ["authorization_code", "refresh_token"]) or "",
        client_auth=client_auth,
        sends_issuer=bool(
            found.authorization_response_iss_parameter_supported))


def _check_scheme(server_url: str, url: str) -> None:
    if server_url.startswith("https://") and not url.startswith("https://"):
        raise McpAuthError(f"{host_of(server_url)} sends the sign-in to an "
                           f"address without HTTPS: {url}")


def register(server: AuthServer, redirect_uri: str) -> dict:
    """Register Codee. Returns what the token requests need, to be stored."""
    metadata = {
        "client_name": "Codee",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": server.client_auth,
    }
    if server.scope:
        metadata["scope"] = server.scope
    response = _request("POST", server.register_url, json=metadata)
    answer = _json(response)
    client_id = answer.get("client_id")
    if response.status_code not in (200, 201) or not client_id:
        raise McpAuthError(f"{host_of(server.register_url)} did not register "
                           f"Codee: {_reason(response, answer)}")
    client_auth = answer.get("token_endpoint_auth_method") or server.client_auth
    client_secret = answer.get("client_secret") or ""
    if client_auth not in CLIENT_AUTH or (
            client_auth != "none" and not client_secret):
        raise McpAuthError(f"{host_of(server.register_url)} registered Codee "
                           "in a way that Codee does not support.")
    return {"client_id": client_id, "client_secret": client_secret,
            "client_auth": client_auth, "token_url": server.token_url,
            "resource": server.resource}


def new_verifier() -> str:
    return secrets.token_urlsafe(64)


def authorization_url(server: AuthServer, client: dict, redirect_uri: str,
                      state: str, verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    query = {
        "response_type": "code",
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
        "code_challenge_method": "S256",
        "resource": server.resource,
    }
    if server.scope:
        query["scope"] = server.scope
        if "offline_access" in server.scope.split():
            query["prompt"] = "consent"
    joint = "&" if urlsplit(server.authorize_url).query else "?"
    return server.authorize_url + joint + urlencode(query)


def exchange_code(client: dict, redirect_uri: str, code: str,
                  verifier: str) -> dict:
    return _tokens(client, {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": redirect_uri, "code_verifier": verifier})


def refresh(client: dict) -> dict:
    return _tokens(client, {
        "grant_type": "refresh_token",
        "refresh_token": client["refresh_token"]})


def _tokens(client: dict, form: dict) -> dict:
    """``access_token``, ``refresh_token``, ``lifetime`` and ``expires_at``."""
    form = {**form, "client_id": client["client_id"],
            "resource": client["resource"]}
    auth = None
    if client["client_auth"] == "client_secret_post":
        form["client_secret"] = client["client_secret"]
    elif client["client_auth"] == "client_secret_basic":
        auth = (quote(client["client_id"], safe=""),
                quote(client["client_secret"], safe=""))
    response = _request("POST", client["token_url"], data=form, auth=auth,
                        headers={"Accept": "application/json"})
    answer = _json(response)
    if response.status_code != 200 or not answer.get("access_token"):
        # A busy or broken server says nothing about the sign-in.
        is_refusal = (400 <= response.status_code < 500
                      and response.status_code not in (408, 429))
        raise (McpAuthRefused if is_refusal else McpAuthError)(
            f"{host_of(client['token_url'])} gave no token: "
            f"{_reason(response, answer)}")
    refresh_token = answer.get("refresh_token") or form.get("refresh_token", "")
    try:
        lifetime = int(answer.get("expires_in"))
    except (TypeError, ValueError):
        # Not the same as 0, which says that the token is over now.
        lifetime = DEFAULT_LIFETIME if refresh_token else None
    if lifetime is not None and lifetime <= 0 and not refresh_token:
        raise McpAuthError(f"{host_of(client['token_url'])} gave a token that "
                           "is already over.")
    return {"access_token": answer["access_token"],
            "refresh_token": refresh_token, "lifetime": lifetime or 0,
            # 0: the server gave no end, and Codee cannot renew it.
            "expires_at": 0 if lifetime is None else time.time() + lifetime}


def _json(response: requests.Response) -> dict:
    try:
        answer = response.json()
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def _reason(response: requests.Response, answer: dict) -> str:
    """The status and the kind of the error, for the user and for the log.

    Not the text of the server: it can repeat a token or a client secret.
    """
    name = error_name(answer.get("error"))
    return f"HTTP {response.status_code}" + (f" ({name})" if name else "")


def error_name(value: object) -> str:
    """``value`` if it is an error that the OAuth standards name, else ""."""
    return value if value in ERRORS else ""
