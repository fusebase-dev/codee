"""The remote MCP servers of the Integrations page: their sign-in, and what an
agent run gets of them.

Codee signs in and renews the tokens. An agent gets each server with a token
that is ready to use, so a run with nobody in front of it works too. The token
goes to the agent's process in an environment variable, and its MCP config only
names that variable: no token is in a file, in the arguments or in a log.
"""
import asyncio
import re
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from filelock import FileLock

from codee.lib import mcp_oauth
from codee.lib.mcp_config import read_mcp_servers
from codee.lib.mcp_oauth import McpAuthError, McpAuthRefused
from codee_database import custom_mcp_servers as store
from codee_database import oauth_tokens
from codee_database.custom_mcp_servers import (
    HEADER, NO_AUTH, OAUTH, CustomMcpServer)
from codee_main_context.context import CodeeMainContext, data_dir
from codee_main_context.logging import get_logger

log = get_logger(__name__)

CALLBACK_PATH = "/api/oauth/mcp/{id}/callback"
START_PATH = "/api/oauth/mcp/{id}/start"

# A run cannot renew its token, and it can take 2 hours. So a run starts with
# this much time left on the token if the server gives that much. A token that
# lives shorter is renewed after half of its life, not before each run.
TOKEN_TIME_LEFT = 2 * 60 * 60
TEST_TIMEOUT = 30

# What each of the agents accepts as a server name.
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")

SIGN_IN_FIRST = "Sign in to this server first."
SIGN_IN_ENDED = "The sign-in ended. Sign in again."
CHANGED = "The server was changed or deleted. Try again."


# --- For the agents -----------------------------------------------------------

def run_servers(root: Path) -> dict[str, dict]:
    """The servers that are on, as ``read_mcp_servers`` gives them, ready to use.

    A server that Codee cannot sign in to is left out: a run without one tool
    is better than no run.
    """
    context = CodeeMainContext(data_dir=data_dir(root))
    if not (context.data_dir / "codee.db").exists():
        return {}
    try:
        servers = [item for item in store.servers(context) if item.enabled]
    except Exception as exc:
        log.error("Cannot read the custom MCP servers: %s", exc)
        return {}
    ready = []
    for server in servers:
        try:
            server = with_fresh_token(context, server)
            ready.append((server, auth_headers(server)))
        except Exception as exc:
            # The text of an unknown error can hold a part of the secret.
            log.warning("The agent runs without the MCP server %s: %s",
                        server.name, exc if isinstance(exc, McpAuthError)
                        else type(exc).__name__)
    result = {}
    for server, headers in ready:
        # The renewal of another server can take longer than this token had.
        if server.token_is_over:
            log.warning("The agent runs without the MCP server %s: its token "
                        "ended before the run started.", server.name)
        else:
            result[server.name] = {"url": server.url, "headers": headers}
    return result


def run_servers_env(root: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """``run_servers`` with a variable name in place of each header value, and
    the variables for the environment of the agent."""
    servers, env = {}, {}
    for name, server in run_servers(root).items():
        variables = {}
        for header, value in server["headers"].items():
            variables[header] = f"CODEE_MCP_TOKEN_{len(env)}"
            env[variables[header]] = value
        servers[name] = {"url": server["url"], "headers": variables}
    return servers, env


def mcp_config_json(servers: dict[str, dict]) -> dict:
    """The servers of ``run_servers_env`` as Claude Code and Copilot read them."""
    return {"mcpServers": {
        name: {"type": "http", "url": server["url"],
               "headers": {header: f"${{{variable}}}" for header, variable
                           in server["headers"].items()}}
        for name, server in servers.items()}}


# --- Tokens -------------------------------------------------------------------

def auth_headers(server: CustomMcpServer) -> dict[str, str]:
    """The headers that sign a request in. Raises McpAuthError."""
    if server.auth == NO_AUTH:
        return {}
    if server.auth == HEADER:
        if not server.secret.get("value"):
            raise McpAuthError("The header has no value. Edit the server.")
        return {server.secret["header"]: server.secret["value"]}
    return {"Authorization": f"Bearer {server.secret['access_token']}"}


def with_fresh_token(context: CodeeMainContext, server: CustomMcpServer,
                     renew: bool = False) -> CustomMcpServer:
    """``server`` with a token that is ready to use. Raises McpAuthError.

    The URL and the token of the result always belong together.
    """
    if server.auth != OAUTH or (
            not renew and _has_time_left(server.secret)):
        return server
    # The admin UI and the executor are two processes, and a refresh token
    # often works one time only.
    with FileLock(context.data_dir / f"mcp-refresh-{server.id}.lock"):
        latest = store.get(context, server.id)
        if latest is None or (latest.url, latest.auth, latest.enabled) != (
                server.url, server.auth, server.enabled):
            raise McpAuthError(CHANGED)
        if not latest.has_token:
            raise McpAuthError(SIGN_IN_FIRST)
        if latest.sealed != server.sealed and _has_time_left(latest.secret):
            return latest
        return _renew(context, latest, renew)


def _has_time_left(secret: dict) -> bool:
    if not secret.get("access_token") or secret.get("renewal_failed"):
        return False
    if not secret["expires_at"]:
        return True
    return (secret["expires_at"] - time.time()
            > min(TOKEN_TIME_LEFT, secret["lifetime"] / 2))


def _renew(context: CodeeMainContext, server: CustomMcpServer,
           force: bool) -> CustomMcpServer:
    """Only for ``with_fresh_token``, which holds the lock."""
    if force:  # The server refused the token, so no time is left on it.
        server = replace(server, secret={**server.secret,
                                         "expires_at": time.time()})
    secret = server.secret
    if not secret["refresh_token"]:
        if not server.token_is_over:
            return server
        store.replace_secret(context, server, {})
        raise McpAuthRefused(SIGN_IN_ENDED)
    try:
        tokens = mcp_oauth.refresh(secret)
    except McpAuthRefused as exc:
        store.replace_secret(context, server, {})
        log.warning("MCP server %s needs a new sign-in: %s", server.name, exc)
        raise McpAuthRefused(SIGN_IN_ENDED) from None
    except McpAuthError as exc:
        # The page shows each failed renewal, also when the token still works.
        failed = store.replace_secret(context, server,
                                      {**secret, "renewal_failed": True})
        if failed is None:
            raise McpAuthError(CHANGED) from None
        # Checked after the request: it can take longer than the token had.
        if failed.token_is_over:
            raise
        log.warning("Cannot renew the token of MCP server %s: %s",
                    server.name, exc)
        return failed
    is_over = replace(server, secret=tokens).token_is_over
    renewed = store.replace_secret(
        context, server, {**secret, **tokens, "renewal_failed": is_over})
    if renewed is None:
        raise McpAuthError(CHANGED)
    if is_over:
        raise McpAuthError("The sign-in server gave a token that is already "
                           "over.")
    return renewed


# --- For the Integrations page ------------------------------------------------

def save_server(context: CodeeMainContext, root: Path, server_id: int | None,
                name: str, url: str, auth: str, header: str = "",
                value: str = "") -> CustomMcpServer:
    """Check the form and store it. Raises McpAuthError with the reason if not.

    A server with a header or with no sign-in must answer first, so "Connected"
    is true. One with OAuth gets its status from the sign-in.
    """
    name, url = name.strip(), url.strip()
    header, value = header.strip(), value.strip()
    current = store.get(context, server_id) if server_id is not None else None
    if server_id is not None and current is None:
        raise McpAuthError("This server was deleted.")
    if not _NAME.fullmatch(name):
        raise McpAuthError("Use letters, digits, - and _ in the name, "
                           "64 characters at most.")
    if name in read_mcp_servers(root):
        raise McpAuthError(f"The project already has a server {name} in its "
                           ".mcp.json. Use a different name.")
    if any(item.name.lower() == name.lower() and item.id != server_id
           for item in store.servers(context)):
        raise McpAuthError(f"A server with the name {name} already exists.")
    _check_url(url)

    # A secret goes only to the address it was given for.
    same = current is not None and current.url == url and current.auth == auth
    secret = None if same else {}
    if auth == HEADER:
        if not _HEADER_NAME.fullmatch(header):
            raise McpAuthError("Enter the name of the header, for example "
                               "Authorization.")
        value = value or (current.secret.get("value", "") if same else "")
        if not value:
            raise McpAuthError("Enter the value of the header.")
        if not (value.isascii() and value.isprintable()):
            raise McpAuthError("The value of the header has characters that a "
                               "header cannot have.")
        secret = {"header": header, "value": value}
    if auth != OAUTH:
        _list_tools(url, {header: value} if auth == HEADER else {})
    try:
        if current is None:
            server_id = store.add(context, name, url, auth, secret)
        elif not store.update(context, current, name, url, auth, secret):
            raise McpAuthError(CHANGED)
    except ValueError as exc:
        raise McpAuthError(str(exc)) from None
    if not same:
        oauth_tokens.delete_pending(f"mcp:{server_id}", main_context=context)
    return store.get(context, server_id)


def _check_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        valid = (parts.scheme in ("http", "https") and parts.hostname
                 and parts.port != 0 and not re.search(r"[\s{}]", url))
    except ValueError:
        valid = False
    if not valid:
        raise McpAuthError("Enter the full address of the server, for example "
                           "https://example.com/mcp.")
    if parts.username or parts.password:
        raise McpAuthError("Do not put a password in the address. Use "
                           "Header / API key.")


def delete_server(context: CodeeMainContext, server_id: int) -> None:
    store.delete(context, server_id)
    oauth_tokens.delete_pending(f"mcp:{server_id}", main_context=context)


def test_server(context: CodeeMainContext, server_id: int) -> int:
    """Connect as an agent does. Returns the number of tools."""
    server = store.get(context, server_id)
    if server is None:
        raise McpAuthError("This server was deleted.")
    if server.auth == OAUTH and not server.has_token:
        raise McpAuthError(SIGN_IN_FIRST)
    server = with_fresh_token(context, server)
    try:
        return _list_tools(server.url, auth_headers(server))
    except McpAuthRefused:
        if server.auth != OAUTH:
            raise
    # The server can end a token before its time.
    server = with_fresh_token(context, server, renew=True)
    try:
        return _list_tools(server.url, auth_headers(server))
    except McpAuthRefused:
        # Only the token that was refused, not one that came after it.
        store.replace_secret(context, server, {})
        raise


def _list_tools(url: str, headers: dict[str, str]) -> int:
    """Raises McpAuthRefused if the server refuses the headers."""
    # Here, because each agent run imports this module and does not need them.
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    statuses: list[int] = []

    async def note_status(response) -> None:
        statuses.append(response.status_code)

    async def connect() -> int:
        async with asyncio.timeout(TEST_TIMEOUT):
            async with httpx2.AsyncClient(
                    headers=headers, timeout=TEST_TIMEOUT,
                    event_hooks={"response": [note_status]}) as http:
                async with Client(streamable_http_client(
                        url, http_client=http)) as client:
                    count, cursor = 0, None
                    while True:
                        page = await client.list_tools(cursor=cursor)
                        count += len(page.tools)
                        cursor = page.next_cursor
                        if not cursor:
                            return count

    try:
        return asyncio.run(connect())
    except Exception as exc:
        host = mcp_oauth.host_of(url)
        log.debug("MCP test of %s failed: %s, HTTP %s", host,
                  type(exc).__name__, statuses)
        if 401 in statuses or 403 in statuses:
            raise McpAuthRefused(f"{host} refused the sign-in.") from None
        if isinstance(exc, TimeoutError):
            raise McpAuthError(f"{host} did not answer in {TEST_TIMEOUT} "
                               "seconds.") from None
        if not statuses:
            raise McpAuthError(f"Codee cannot reach {host}.") from None
        if statuses[-1] >= 300:
            raise McpAuthError(f"{host} answered with HTTP {statuses[-1]}. "
                               "Check the address.") from None
        raise McpAuthError(f"{host} does not answer as an MCP server. Check "
                           "the address.") from None


# --- Sign-in ------------------------------------------------------------------

def start_sign_in(context: CodeeMainContext, server_id: int,
                  base_url: str) -> str:
    """The address to send the browser to. Raises McpAuthError.

    Codee registers again for each sign-in. The tokens in use keep the client
    they were given to until the new sign-in is complete.
    """
    server = store.get(context, server_id)
    if server is None or server.auth != OAUTH:
        raise McpAuthError("This server was deleted or does not use OAuth.")
    # Two persons can sign in at the same time, see complete_sign_in. Before the
    # requests below, so a slow one does not change the order.
    number = store.next_sign_in(context, server_id)
    redirect_uri = base_url + CALLBACK_PATH.format(id=server_id)
    auth_server = mcp_oauth.discover(server.url)
    client = mcp_oauth.register(auth_server, redirect_uri)
    state, verifier = mcp_oauth.new_verifier(), mcp_oauth.new_verifier()
    # The callback needs more than the verifier, and there can be a client
    # secret in it, so the column holds it all, encrypted.
    flow = store.seal(context, {
        "verifier": verifier, "client": client, "url": server.url,
        "sign_in": number,
        "issuer": auth_server.issuer, "sends_issuer": auth_server.sends_issuer})
    oauth_tokens.create_pending(f"mcp:{server_id}", state, flow, redirect_uri,
                                main_context=context)
    return mcp_oauth.authorization_url(auth_server, client, redirect_uri,
                                       state, verifier)


def complete_sign_in(context: CodeeMainContext, server_id: int, code: str,
                     state: str, issuer: str | None) -> str:
    """Store the tokens. Returns the server's name. Raises McpAuthError.

    A sign-in does not replace one that started later: the answer of the first
    one can come last, and it can be for a different account.
    """
    pending = oauth_tokens.consume_pending(
        f"mcp:{server_id}", state, main_context=context)
    server = store.get(context, server_id)
    flow = store.unseal(context, pending["code_verifier"]) if pending else {}
    if not flow or server is None or server.auth != OAUTH \
            or server.url != flow["url"]:
        raise McpAuthError("This sign-in was already used or is too old. "
                           "Sign in again.")
    # RFC 9207: the answer must come from the server that Codee asked.
    if (issuer is None and flow["sends_issuer"]) or (
            issuer is not None and issuer != flow["issuer"]):
        raise McpAuthError("The answer came from a different sign-in server.")
    tokens = mcp_oauth.exchange_code(flow["client"], pending["redirect_uri"],
                                     code, flow["verifier"])
    # Under the lock of the renewal: one that runs now ends first.
    with FileLock(context.data_dir / f"mcp-refresh-{server_id}.lock"):
        server = store.get(context, server_id)
        # Also if the tokens of the newer one were removed after that.
        if server and server.completed_sign_in > flow["sign_in"]:
            raise McpAuthError("There was a newer sign-in to this server. To "
                               "use this account, sign in again.")
        if server is None or server.auth != OAUTH \
                or server.url != flow["url"] or not store.replace_secret(
                    context, server, {**flow["client"], **tokens},
                    flow["sign_in"]):
            raise McpAuthError("The server changed during the sign-in. "
                               "Sign in again.")
    return server.name
