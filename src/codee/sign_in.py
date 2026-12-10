"""One check in front of each HTTP request and each websocket of the admin UI.

It does nothing until a plugin that signs users in (``SIGNS_IN_USERS``) is on.
Then pages, frontend files, the API, all plugin routes and the live connection of
the pages are closed to a person who is not signed in. Only the ``PUBLIC_PATHS``
of the plugins stay open.
"""
import base64
import html
import json
import secrets
import sqlite3
import time
from urllib.parse import quote, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection, Request
from starlette.responses import (
    HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response)
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from codee.admin_service import (
    CHOOSE_ACCOUNT, PLUGIN_CALLBACK_PATH, SIGN_IN_LINK_PATH, AdminService)
from codee.lib.plugins import (
    SignInNotLoadedError, active_plugins, active_sign_in_plugin,
    disabled_plugin_names)
from codee_database import ui_sessions
from codee_main_context.context import read_settings
from codee_main_context.logging import get_logger
from codee_plugin_abstract.plugin import (
    USER_SCOPE_KEY, AbstractCodeePlugin, SignInError, SignInSetupError)

log = get_logger(__name__)

SIGN_IN_PATH = "/sign-in"
SIGN_OUT_PATH = "/sign-out"
USER_HEADER = b"x-forwarded-email"
# For the sidebar. A proxy sends the header above also while the plugin is off,
# and then there is no session that "Sign out" could end.
OWN_USER_HEADER = b"x-codee-user"

# From the sign-in. Use of Codee does not make it longer.
SESSION_SECONDS = 7 * 24 * 3600
# Longer than the session: a browser that still has the cookie did not sign out,
# so it goes to the provider without a click.
SESSION_COOKIE_SECONDS = 30 * 24 * 3600
# For an admin who came in with a link: the time to correct the settings.
LINK_SESSION_SECONDS = 3600
STARTED_SECONDS = 10 * 60
# Longer than the time for the sign-in: a person who is too late still comes
# back to the address that they opened. Not a day: many large cookies make a
# request that the server refuses.
STARTED_COOKIE_SECONDS = 3600
MAX_ADDRESS = 2000

SESSION_COOKIE = "codee"
# One cookie for each started sign-in, so two tabs do not disturb each other.
STARTED_COOKIE = "codee-sign-in-"

CLOSED = ("Codee is closed, because it cannot read its settings. Correct "
          ".codee/settings.json on the Codee host.")
NO_DATABASE = "Codee cannot use its database now. Try again in some minutes."
TOO_LONG = "The sign-in took too long. Sign in again."
LINK_ENDED = "This link was already used or has expired."

# Its own service instance, as in admin_api: it runs outside any Reflex session.
_service = AdminService()


class SignInGate:
    """The ASGI app around the complete admin UI."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive,
                       send: Send) -> None:
        if scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # In a thread: it reads files and can wait for the provider.
        result = await run_in_threadpool(check, scope)
        if isinstance(result, Response):
            await result(scope, receive, send)
        else:
            await self.app(result, receive, send)

    async def _websocket(self, scope: Scope, receive: Receive,
                         send: Send) -> None:
        """Check the connection, and then each message again.

        The browser answers a ping of Reflex each 25 seconds. So an open page
        that does nothing also finds the end of its session.
        """
        refuse = WebSocketClose(code=1008)
        result = await run_in_threadpool(check, scope)
        if isinstance(result, Response):
            await refuse(scope, receive, send)
            return
        headers = list(result["headers"])

        async def checked_receive() -> Message:
            message = await receive()
            if message["type"] != "websocket.receive":
                return message
            result = await run_in_threadpool(check, scope)
            if isinstance(result, Response):
                await refuse(scope, receive, send)
                return {"type": "websocket.disconnect", "code": 1008}
            # Reflex reads the headers for each event. After the plugin is turned
            # off, an open page must not show a user any more.
            headers[:] = result["headers"]
            return message

        await self.app({**result, "headers": headers}, checked_receive, send)


def check(scope: Scope) -> Scope | Response:
    """The scope for the app, or the answer to a request that must not reach it."""
    try:
        # Not load_settings(): for a damaged file it gives the defaults. There
        # the plugin is off, so Codee would be open to everyone.
        settings = read_settings(_service.data_dir)
        plugin = active_sign_in_plugin(_service.plugins, settings)
        if plugin is None:
            # Only the check sets this header, also with the plugin off. The
            # proxy header and the cookies stay: MCP and the Chrome panel use them.
            return {**scope, "headers": [(name, value)
                                         for name, value in scope["headers"]
                                         if name != OWN_USER_HEADER]}
        values = dict(settings.plugin_settings.get(plugin.NAME, {}))
        off = disabled_plugin_names(_service.plugins, settings)
        public = {path for item in active_plugins(_service.plugins, off).plugins
                  for path in item.PUBLIC_PATHS}
    except SignInNotLoadedError as error:
        return PlainTextResponse(str(error), 503)
    except Exception as error:
        log.error("Codee UI is closed: %r", error)
        return PlainTextResponse(CLOSED, 503)
    try:
        if scope["type"] == "websocket":
            return _check_websocket(HTTPConnection(scope))
        return _check_user(Request(scope), plugin, values, public)
    except sqlite3.Error as error:
        # Not 401: the person is possibly signed in.
        log.error("Cannot check who is signed in: %s", error)
        return PlainTextResponse(NO_DATABASE, 503)


def _check_websocket(connection: HTTPConnection) -> Scope | Response:
    # A websocket has no CORS: each site can open it with the cookie of the user.
    # A browser always sends the origin here, so "no origin" is refused too.
    if connection.headers.get("origin") == _service.admin_origin():
        email = ui_sessions.email(_service.context,
                                  _cookie(connection, SESSION_COOKIE))
        if email:
            return _with_user(connection.scope, email)
    return Response(status_code=403)


def _check_user(request: Request, plugin: AbstractCodeePlugin,
                values: dict[str, str], public: set[str]) -> Scope | Response:
    path = request.scope["path"]
    if path == SIGN_IN_PATH:
        return _start(plugin, values, request.query_params.get("next", "/"),
                      choose_account=True)
    if path == SIGN_IN_LINK_PATH and request.method == "GET":
        return _open_link(request.query_params.get("token", ""))

    callback = path == PLUGIN_CALLBACK_PATH.format(name=plugin.NAME)
    if callback:
        started = _started_sign_in(request)
        if started:
            return _complete(plugin, values, request, started)

    token = _cookie(request, SESSION_COOKIE) if _from_own_page(request) else ""
    if token and path == SIGN_OUT_PATH and request.method == "POST":
        # Also for a session that has ended: with the cookie, the next page would
        # sign the person in again without a click.
        ui_sessions.delete(_service.context, token)
        response = Response(status_code=204)
        _set_cookie(response, SESSION_COOKIE, "", 0)
        return response
    email = ui_sessions.email(_service.context, token)
    # The callback goes on to its route in admin_api only for a signed-in admin,
    # who tests new settings.
    if email or path in public:
        return _with_user(request.scope, email)
    if callback:
        return sign_in_page("/", TOO_LONG)
    if request.method == "GET" and "text/html" in request.headers.get(
            "accept", ""):
        address = _address(request.scope)
        if token:
            return _start(plugin, values, address, choose_account=False)
        return sign_in_page(address)
    return JSONResponse({"error": "Sign in to Codee"}, 401)


def _start(plugin: AbstractCodeePlugin, values: dict[str, str], address: str,
           choose_account: bool) -> Response:
    """Send the browser to the provider. After the sign-in it opens ``address``."""
    if not address.startswith("/") or len(address) > MAX_ADDRESS:
        address = "/"
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    try:
        url = plugin.sign_in_url(
            values, _service.plugin_redirect_uri(plugin.NAME), state, verifier)
    except SignInError as error:
        return sign_in_page(address, str(error), setup=True)
    if choose_account:
        url += CHOOSE_ACCOUNT
    response = RedirectResponse(url, 303)
    started = json.dumps({"state": state, "verifier": verifier,
                          "address": address, "time": time.time()})
    # base64: a browser drops a cookie of more than 4,096 bytes, and JSON in
    # quotes makes a long address up to three times longer.
    _set_cookie(response, STARTED_COOKIE + state[:12],
                base64.urlsafe_b64encode(started.encode()).decode(),
                STARTED_COOKIE_SECONDS)
    return response


def _started_sign_in(request: Request) -> dict | None:
    """What ``_start`` put in the cookie for the ``state`` of this callback."""
    state = request.query_params.get("state", "")
    try:
        started = json.loads(base64.urlsafe_b64decode(
            _cookie(request, STARTED_COOKIE + state[:12])))
        # The slash again: without HTTPS, a different local app can set cookies.
        correct = (started["state"] == state
                   and started["address"].startswith("/"))
        return started if correct else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _complete(plugin: AbstractCodeePlugin, values: dict[str, str],
              request: Request, started: dict) -> Response:
    """The provider sent the browser back: start the session, or say why not."""
    params, address = request.query_params, started["address"]
    if time.time() - started["time"] > STARTED_SECONDS:
        response = sign_in_page(address, TOO_LONG)
    elif params.get("error"):
        response = sign_in_page(address, plugin.refusal(
            params.get("error_description") or params["error"]))
    else:
        try:
            email = plugin.complete_sign_in(
                values, _service.plugin_redirect_uri(plugin.NAME),
                params.get("code", ""), started["verifier"])
            # The address starts with a slash and comes after our own origin, so
            # it cannot open a different site.
            response = RedirectResponse(_service.admin_origin() + address, 303)
            _start_session(response, email.strip().lower())
        except SignInError as error:
            response = sign_in_page(address, str(error),
                                    setup=isinstance(error, SignInSetupError))
    _set_cookie(response, STARTED_COOKIE + started["state"][:12], "", 0)
    return response


def _open_link(token: str) -> Response:
    """Let an admin in with a link from the host, to correct the settings."""
    user = ui_sessions.take_link(_service.context, token)
    if user is None:
        return sign_in_page("/plugins", LINK_ENDED, setup=True)
    log.warning("A person opened Codee UI with a link of codee-agent sign-in-link")
    response = RedirectResponse(_service.admin_origin() + "/plugins", 303)
    # The cookie ends with the session. After that, the browser shows the sign-in
    # page and does not go to the provider, where the sign-in possibly fails.
    _start_session(response, user, LINK_SESSION_SECONDS, LINK_SESSION_SECONDS)
    return response


def _start_session(response: Response, email: str,
                   seconds: int = SESSION_SECONDS,
                   cookie_seconds: int = SESSION_COOKIE_SECONDS) -> None:
    _set_cookie(response, SESSION_COOKIE,
                ui_sessions.create(_service.context, email, seconds),
                cookie_seconds)


def replace_all_sessions(response: Response, email: str) -> None:
    """Only the browser that gets ``response`` is signed in after this."""
    ui_sessions.delete_all(_service.context)
    _start_session(response, email)


def _with_user(scope: Scope, email: str | None) -> Scope:
    """The scope for the app: with the user, and without our cookies.

    Reflex sends the request headers to the page, where a script could read the
    cookie. A client can send the user headers too, so all copies go out first.
    """
    headers = []
    for name, value in scope["headers"]:
        if name in (USER_HEADER, OWN_USER_HEADER):
            continue
        if name == b"cookie":
            value = b"; ".join(part.strip() for part in value.split(b";")
                               if not _is_own_cookie(part))
            if not value:
                continue
        headers.append((name, value))
    if email:
        headers += [(USER_HEADER, email.encode()),
                    (OWN_USER_HEADER, email.encode())]
    # Behind an HTTPS proxy the request comes as http. A redirect of the app must
    # stay on https.
    scheme = scope["scheme"]
    if _is_https():
        scheme = "wss" if scope["type"] == "websocket" else "https"
    return {**scope, "scheme": scheme, "headers": headers, USER_SCOPE_KEY: email}


def _from_own_page(request: Request) -> bool:
    """Whether the session cookie counts for this request.

    Reflex lets each site read its answers (CORS), and the browser sends the
    cookie also for other hosts of the same domain.
    """
    origin = request.headers.get("origin", "")
    return (origin in ("", _service.admin_origin())
            or origin.startswith("chrome-extension://"))


def _is_https() -> bool:
    return _service.admin_origin().startswith("https://")


def _address(scope: Scope) -> str:
    """Path and query as the browser sent them."""
    path = scope.get("raw_path") or quote(scope["path"]).encode()
    query = scope["query_string"]
    return (path + (b"?" + query if query else b"")).decode("latin-1")


def _cookie_name(name: str) -> str:
    # __Host-: a different host of the domain cannot set it. It needs HTTPS.
    return f"__Host-{name}" if _is_https() else name


def _cookie(request: HTTPConnection, name: str) -> str:
    return request.cookies.get(_cookie_name(name), "")


def _set_cookie(response: Response, name: str, value: str,
                seconds: int) -> None:
    response.set_cookie(_cookie_name(name), value, max_age=seconds, path="/",
                        httponly=True, samesite="lax", secure=_is_https())


def _is_own_cookie(part: bytes) -> bool:
    name = part.partition(b"=")[0].strip().decode("latin-1")
    name = name.removeprefix("__Host-")
    return name == SESSION_COOKIE or name.startswith(STARTED_COOKIE)


# In the head of each page. Reflex tries a closed websocket again for ever and
# shows no reason. So ask why it closed, and load the page again if Codee does not
# let this person in: the answer is then the sign-in, or the reason why Codee is
# closed. Not while the browser opens a page: that would cancel it.
PAGE_SCRIPT = """
(() => {
  const WAIT = 30000;
  let leaving = 0;
  addEventListener("beforeunload", () => { leaving = Date.now(); });
  async function askWhy() {
    const answer = await fetch("/ping").catch(() => null);
    const refused = answer?.status === 401 || (answer?.status === 503
      && (await answer.text()).startsWith("Codee is closed"));
    if (!refused || Date.now() - leaving < WAIT) return;
    leaving = Date.now();
    location.reload();
  }
  window.WebSocket = class extends WebSocket {
    constructor(...args) {
      super(...args);
      this.addEventListener("close", askWhy);
    }
  };

  // A click in the menu loads the file of the new page. If Codee refuses the
  // file, React Router loads the old page again. Open the new page instead.
  let clicked = "";
  addEventListener("click", (event) => {
    const link = event.target.closest?.("a[href]");
    const here = link && link.origin === location.origin && !link.target
      && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
    clicked = here ? link.href : "";
  }, true);
  window.navigation?.addEventListener("navigate", (event) => {
    const address = clicked;
    clicked = "";
    if (event.navigationType !== "reload" || !address) return;
    event.preventDefault();
    location.assign(address);
  });
})();
"""

PAGE_STYLE = """
:root { color-scheme: light dark;
  --page: light-dark(#f2f5fb, #151613); --surface: light-dark(#fff, #1b1c19);
  --border: light-dark(#dbe1ec, #3a3b37); --text: light-dark(#1b2440, #ecece9);
  --muted: light-dark(#5d687f, #9c9d96); --accent: light-dark(#2f6fd6, #8b6cf0); }
body { margin: 0; min-height: 100vh; display: grid; place-items: center;
  padding: 1rem; box-sizing: border-box; background: var(--page);
  color: var(--text); font: 15px/1.5 "IBM Plex Sans", system-ui, sans-serif; }
main { width: 100%; max-width: 23rem; box-sizing: border-box; padding: 2rem;
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 6px; }
.mark { width: 2.5rem; height: 2.5rem; display: grid; place-items: center;
  color: #fff; background: var(--accent); border-radius: 6px; }
h1 { font-size: 1.35rem; margin: 1.25rem 0 .25rem; }
p { margin: 0; color: var(--muted); overflow-wrap: anywhere; }
a { display: flex; gap: .75rem; align-items: center; justify-content: center;
  margin-top: 1.5rem; padding: .65rem 1rem; color: var(--text);
  text-decoration: none; font-weight: 600; border: 1px solid var(--border);
  border-radius: 6px; }
a:hover, a:focus-visible { border-color: var(--accent); }
a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.help { margin-top: 1rem; font-size: .9rem; }
code { font: .85rem "IBM Plex Mono", monospace; color: var(--text); }
.error { margin-top: 1rem; padding: .65rem .8rem; border-radius: 6px;
  color: light-dark(#8f2012, #ffb4a6); background: light-dark(#fdeeea, #3a1c16); }
"""

MICROSOFT_LOGO = (
    '<svg width="18" height="18" viewBox="0 0 21 21" aria-hidden="true">'
    '<path fill="#f25022" d="M1 1h9v9H1z"/><path fill="#7fba00" d="M11 1h9v9h-9z"/>'
    '<path fill="#00a4ef" d="M1 11h9v9H1z"/><path fill="#ffb900" d="M11 11h9v9h-9z"/>'
    '</svg>')

# The same help is on the plugin card, but the card is behind the sign-in.
SETUP_HELP = ('<p class="help">If you manage this Codee, run <code>uv run '
              'codee-agent sign-in-link</code> in its project folder and open the '
              'link that it prints.</p>')


def sign_in_page(address: str, error: str = "", setup: bool = False) -> Response:
    """The page with the sign-in button. ``address`` opens after the sign-in.

    ``setup``: only a person who manages this Codee can correct the error.
    """
    # Here, because admin imports this module.
    from codee.admin import FAVICON, LOGO

    # With our own origin: the provider sends the user back there, and the
    # cookie of the started sign-in must be there too.
    link = f"{_service.admin_origin()}{SIGN_IN_PATH}?{urlencode({'next': address})}"
    problem = ""
    if error:
        problem = f'<p class="error" role="alert">{html.escape(error)}</p>'
    if setup:
        problem += SETUP_HELP
    # ponytail: the button names Microsoft. Take the name and the logo from the
    # plugin when there is a second one that signs users in.
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in | Codee</title>
<link rel="icon" type="image/svg+xml" href="{FAVICON}">
<style>{PAGE_STYLE}</style></head>
<body><main><div class="mark">{LOGO}</div>
<h1>Sign in to Codee</h1><p>Use your work account.</p>{problem}
<a href="{html.escape(link)}">{MICROSOFT_LOGO}Sign in with Microsoft</a>
</main></body></html>""", 401, headers={
        "Cache-Control": "no-store",
        "Referrer-Policy": "same-origin",
        "Content-Security-Policy":
            "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
            "frame-ancestors 'none'; base-uri 'none'"})
