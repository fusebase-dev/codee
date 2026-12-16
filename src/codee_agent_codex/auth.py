"""Signing in a ChatGPT account for Codex, reading its usage, and auth.json.

Codex reads its ChatGPT sign-in from ``$CODEX_HOME/auth.json`` (``~/.codex``
by default) at the start of each run. Nothing on its command line can point a
run at another account, so to move Codex to another account Codee writes that
file.

The endpoints are the ones ``codex login`` and ``codex /status`` use (checked
in the codex 0.162 binary). They are not a public API:

* ``https://auth.openai.com/oauth/authorize`` — PKCE sign-in. The redirect URI
  is ``http://localhost:1455/auth/callback``, the only one registered for the
  Codex client. Codee does not listen there, so the browser shows an error page
  and the user pastes back the URL from the address bar (it holds the code).
* ``https://auth.openai.com/oauth/token`` — code exchange (form body) and
  refresh (JSON body). A refresh token is single-use: a refresh gives a new one.
* ``https://chatgpt.com/backend-api/wham/usage`` — the 5-hour (``primary``)
  and weekly (``secondary``) windows, with ``ChatGPT-Account-Id``.

The email, the ChatGPT account id and the plan come from the ``id_token``
claims, so no extra request is necessary to name an account.
"""
import base64
import hashlib
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/oauth/authorize"
TOKEN_URL = f"{ISSUER}/oauth/token"
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
REDIRECT_URI = "http://localhost:1455/auth/callback"
SCOPES = "openid profile email offline_access"
AUTH_CLAIM = "https://api.openai.com/auth"
TIMEOUT_SECONDS = 30

AUTH_NAME = "auth.json"
_OWNER_ONLY = stat.S_IRUSR | stat.S_IWUSR


class CodexAuthError(Exception):
    """The request could not be made, or the answer could not be read."""


class CodexAuthRefused(CodexAuthError):
    """OpenAI said no to the refresh token: the account must sign in again."""


class UsageUnavailable(Exception):
    """The usage could not be read. Says nothing about the allowance."""


@dataclass(frozen=True)
class Tokens:
    id_token: str
    access_token: str
    refresh_token: str
    # From the id_token claims.
    email: str = ""
    account_id: str = ""
    plan: str = ""
    # Access token expiry, milliseconds since the epoch. 0 = unknown.
    expires_at: int = 0


@dataclass(frozen=True)
class Authorization:
    """A sign-in that waits for the pasted callback URL."""

    url: str
    state: str
    code_verifier: str


@dataclass(frozen=True)
class Usage:
    limited: bool
    reason: str = ""
    session_percent: float = -1.0
    weekly_percent: float = -1.0
    # ISO timestamps, "" when not reported.
    session_resets: str = ""
    weekly_resets: str = ""
    windows: dict = field(default_factory=dict)


# --- sign-in -----------------------------------------------------------------

def start_authorization() -> Authorization:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    query = urlencode({
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "state": state,
        "originator": "codex_cli_rs",
    })
    return Authorization(f"{AUTHORIZE_URL}?{query}", state, verifier)


def split_callback(pasted: str) -> tuple[str, str]:
    """The code and the state from the pasted callback URL (or a bare code)."""
    pasted = pasted.strip()
    if "code=" not in pasted:
        return pasted, ""
    query = parse_qs(urlparse(pasted).query or pasted.split("?", 1)[-1])
    return (query.get("code") or [""])[0], (query.get("state") or [""])[0]


def exchange_code(code: str, code_verifier: str) -> Tokens:
    response = _post(TOKEN_URL, data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
        "code_verifier": code_verifier,
    })
    if response.status_code >= 400:
        raise CodexAuthError(f"HTTP {response.status_code}: "
                             f"{response.text[:200]}")
    return tokens_from(_json(response))


def refresh_tokens(refresh_token: str) -> dict:
    """New tokens for ``refresh_token``. Only the fields OpenAI returned."""
    response = _post(TOKEN_URL, json={
        "client_id": CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": "openid profile email",
    })
    # 400/401 here is "expired, reused or revoked" — retrying will not help.
    if response.status_code in (400, 401, 403):
        raise CodexAuthRefused(f"HTTP {response.status_code}: "
                               f"{response.text[:200]}")
    if response.status_code >= 400:
        raise CodexAuthError(f"HTTP {response.status_code}: "
                             f"{response.text[:200]}")
    payload = _json(response)
    return {key: payload[key] for key
            in ("id_token", "access_token", "refresh_token") if payload.get(key)}


def tokens_from(payload: dict) -> Tokens:
    """Tokens plus who they belong to, from a token response or auth.json."""
    id_token = str(payload.get("id_token") or "")
    access_token = str(payload.get("access_token") or "")
    claims = jwt_claims(id_token)
    auth = claims.get(AUTH_CLAIM) if isinstance(claims.get(AUTH_CLAIM), dict) else {}
    exp = jwt_claims(access_token).get("exp")
    return Tokens(
        id_token=id_token, access_token=access_token,
        refresh_token=str(payload.get("refresh_token") or ""),
        email=str(claims.get("email") or ""),
        account_id=str(payload.get("account_id")
                       or auth.get("chatgpt_account_id") or ""),
        plan=str(auth.get("chatgpt_plan_type") or ""),
        expires_at=int(exp) * 1000 if isinstance(exp, int) else 0)


def jwt_claims(token: str) -> dict:
    """The payload of a JWT, unverified. Empty when it is not one."""
    try:
        part = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --- usage -------------------------------------------------------------------

def fetch_usage(access_token: str, account_id: str) -> Usage:
    headers = {"Authorization": f"Bearer {access_token}",
               "Accept": "application/json", "User-Agent": "codex_cli_rs"}
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    try:
        response = requests.get(USAGE_URL, headers=headers,
                                timeout=TIMEOUT_SECONDS)
    except requests.RequestException as error:
        raise UsageUnavailable(f"{type(error).__name__}: {error}") from error
    if response.status_code in (401, 403):
        return Usage(limited=True, reason="the token was rejected "
                                          f"(HTTP {response.status_code})")
    if response.status_code >= 400:
        raise UsageUnavailable(f"HTTP {response.status_code}: "
                               f"{response.text[:200]}")
    try:
        return read_usage(_json(response))
    except CodexAuthError as error:
        raise UsageUnavailable(str(error)) from error


def read_usage(payload: dict) -> Usage:
    """The verdict from a ``wham/usage`` answer. Missing parts = not limited."""
    limits = payload.get("rate_limit")
    limits = limits if isinstance(limits, dict) else {}
    reasons = []
    if limits.get("limit_reached") is True or limits.get("allowed") is False:
        reasons.append("limit reached")
    values = {}
    for name, key in (("session", "primary_window"),
                      ("weekly", "secondary_window")):
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        percent = window.get("used_percent")
        if isinstance(percent, (int, float)) and not isinstance(percent, bool):
            values[f"{name}_percent"] = float(percent)
            if percent >= 100:
                reasons.append(f"{name} at {percent:g}%")
        reset = window.get("reset_at")
        if isinstance(reset, (int, float)) and not isinstance(reset, bool):
            values[f"{name}_resets"] = datetime.fromtimestamp(
                reset, timezone.utc).isoformat()
    return Usage(limited=bool(reasons), reason="; ".join(reasons), **values)


# --- auth.json ---------------------------------------------------------------

def auth_file() -> Path:
    configured = os.environ.get("CODEX_HOME", "").strip()
    return (Path(configured) if configured else Path.home() / ".codex") / AUTH_NAME


def read_auth() -> Tokens:
    """What Codex would sign in with. Empty when there is no ChatGPT sign-in."""
    data = _read_auth_json()
    section = data.get("tokens")
    return tokens_from(section) if isinstance(section, dict) else Tokens("", "", "")


def write_auth(tokens: Tokens, refreshed_at_ms: int = 0) -> None:
    """Sign Codex in as ``tokens``. Other keys in the file are kept.

    ``refreshed_at_ms`` is when the tokens were issued (0 = now). Codex plans
    its own renewal from this time.

    Written through a temp file and a rename, so a run that starts at the same
    moment never reads half a file.
    """
    data = _read_auth_json()
    data.update({
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": tokens.id_token,
                   "access_token": tokens.access_token,
                   "refresh_token": tokens.refresh_token,
                   "account_id": tokens.account_id},
        "last_refresh": (datetime.fromtimestamp(refreshed_at_ms / 1000,
                                                timezone.utc)
                         if refreshed_at_ms else datetime.now(timezone.utc)
                         ).isoformat().replace("+00:00", "Z"),
    })
    path = auth_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".codee.tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(temp, _OWNER_ONLY)
    os.replace(temp, path)


def _read_auth_json() -> dict:
    try:
        data = json.loads(auth_file().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _post(url: str, **kwargs) -> requests.Response:
    try:
        return requests.post(url, timeout=TIMEOUT_SECONDS, **kwargs)
    except requests.RequestException as error:
        raise CodexAuthError(f"{type(error).__name__}: {error}") from error


def _json(response: requests.Response) -> dict:
    try:
        payload = response.json()
    except ValueError as error:
        raise CodexAuthError(f"unreadable response: {error}") from error
    if not isinstance(payload, dict):
        raise CodexAuthError("unreadable response: not an object")
    return payload


def now_ms() -> int:
    return int(time.time() * 1000)
