import base64
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from codee import admin_api, sign_in
from codee.admin_service import AdminService
from codee.lib.plugins import build_plugins
from codee_database import ui_sessions
from codee_files.plugin import FilesPlugin
from codee_main_context.context import (
    CodeeMainContext, Settings, save_settings)
from codee_mcp.plugin import McpPlugin
from codee_plugin_abstract.plugin import (
    USER_SCOPE_KEY, AbstractCodeePlugin, SignInError, SignInSetupError)
from codee_voice.plugin import VoicePlugin

BASE = "https://codee.example.com"
PROVIDER = "https://login.example.com/authorize?"
CALLBACK = "/api/oauth/plugins/microsoft/callback"
PAGE = {"Accept": "text/html,application/xhtml+xml"}
FORGED = {"X-Forwarded-Email": "eve@example.com"}
COOKIE = "__Host-codee"
DAY = 24 * 3600
LINK = "a" * 20

PUBLIC = [("POST", "/mcp"), ("POST", "/mcp/oauth/token"),
          ("POST", "/mcp/oauth/register"),
          ("GET", "/.well-known/oauth-protected-resource"),
          ("GET", "/.well-known/oauth-protected-resource/mcp"),
          ("GET", "/.well-known/oauth-authorization-server")]
CLOSED = ["/", "/skills/review", "/assets/index.js", "/ping", "/_upload",
          "/api/oauth/azure-devops/callback?code=1&state=2",
          "/api/oauth/plugins/teams/callback?code=1&state=2",
          "/p/files/report.html", "/p/voice/codee-extension.zip",
          f"/voice/api/status?link={LINK}", "/test/new-route",
          "/mcp/", "//mcp", "/mcp%2Foauth%2Fauthorize",
          "/mcp/oauth/authorize?client_id=x", "/mcp/oauth/consent"]


class SignInPlugin(AbstractCodeePlugin):
    """The code that comes back from the provider is the email."""
    NAME = "microsoft"
    ENABLED_BY_DEFAULT = False
    SIGNS_IN_USERS = True

    def sign_in_url(self, settings, redirect_uri, state, code_verifier):
        if "tenant" not in settings:
            raise SignInError("Fill in the tenant first.")
        return PROVIDER + urlencode({"state": state, "redirect_uri": redirect_uri})

    def complete_sign_in(self, settings, redirect_uri, code, code_verifier):
        if code == "guest":
            raise SignInError("Guest <b>accounts</b> cannot open this Codee.")
        if code == "expired-secret":
            raise SignInSetupError("The client secret of Codee has expired.")
        return code

    def http_routes(self, host):
        return [Route("/test/new-route", lambda request: JSONResponse({}))]


class Case(unittest.TestCase):
    base = BASE

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = AdminService.__new__(AdminService)
        self.service.root = self.service.data_dir = self.root
        self.service.context = CodeeMainContext(data_dir=self.root)
        self.service.plugins = build_plugins(
            [lambda: SignInPlugin, lambda: McpPlugin, lambda: VoicePlugin,
             lambda: FilesPlugin], data_root=self.root / "plugins")
        for target in (patch.object(sign_in, "_service", self.service),
                       patch.object(admin_api, "_service", self.service),
                       patch.dict("os.environ",
                                  {"CODEE_ADMIN_BASE_URL": self.base})):
            target.start()
            self.addCleanup(target.stop)
        self.turn("microsoft", "mcp", "voice", "files")
        self.seen: list[dict] = []
        self.messages: list[str] = []
        plugin_routes = [route for plugin in self.service.plugins.plugins
                         for route in admin_api._plugin_routes(plugin)]
        self.app = sign_in.SignInGate(Starlette(routes=[
            *plugin_routes, *admin_api.api_app.routes,
            Mount("/", app=self._ui)]))
        self.http = self.browser()

    def turn(self, *on: str) -> None:
        save_settings(self.root, Settings(
            enabled_plugins=list(on),
            plugin_settings={"microsoft": {"tenant": "t"}}))

    async def _ui(self, scope, receive, send) -> None:
        """Stands for Reflex: keeps the scope that it got."""
        self.seen.append(scope)
        if scope["type"] == "websocket":
            websocket = WebSocket(scope, receive, send)
            await websocket.accept()
            try:
                while True:
                    self.messages.append(await websocket.receive_text())
                    await websocket.send_json(self.users(scope))
            except WebSocketDisconnect:
                pass
            return
        await JSONResponse({"ui": True})(scope, receive, send)

    @staticmethod
    def users(scope) -> list[str]:
        """The values of the two user headers that the app gets."""
        return [value.decode() for name, value in scope["headers"]
                if name in (b"x-forwarded-email", b"x-codee-user")]

    def browser(self) -> TestClient:
        return TestClient(self.app, base_url=self.base, follow_redirects=False)

    def start(self, http, address: str) -> str:
        """Open ``address``, click the button, and return the state."""
        page = http.get(address, headers=PAGE)
        self.assertEqual(page.status_code, 401)
        return self.click(http, page)

    def click(self, http, page) -> str:
        link = page.text.partition('<a href="')[2].partition('"')[0]
        self.assertTrue(link.startswith(self.base + "/sign-in?"), link)
        sent = http.get(link.replace("&amp;", "&"))
        self.assertEqual(sent.status_code, 303)
        query = parse_qs(urlsplit(sent.headers["location"]).query)
        self.assertEqual(query["prompt"], ["select_account"])
        self.assertEqual(query["redirect_uri"], [self.base + CALLBACK])
        return query["state"][0]

    def back(self, http, state: str, code: str = "Anna@Example.com", **params):
        return http.get(CALLBACK, headers=PAGE,
                        params={"state": state, "code": code, **params})

    def sign_in(self, http=None, address: str = "/"):
        http = http or self.http
        done = self.back(http, self.start(http, address))
        self.assertEqual(done.status_code, 303)
        return done


class ClosedTest(Case):
    def test_a_stranger_gets_401_on_each_path(self) -> None:
        for headers in ({}, FORGED):
            for path in CLOSED:
                with self.subTest(path=path, headers=headers):
                    answer = self.http.get(path, headers=headers)
                    self.assertEqual(answer.status_code, 401)
                    self.assertEqual(answer.json(), {"error": "Sign in to Codee"})
                    self.assertEqual(self.http.get(
                        path, headers=headers | PAGE).status_code, 401)
        self.assertEqual(self.http.post("/ping", headers=PAGE).status_code, 401)
        self.assertEqual(self.seen, [])

    def test_the_mcp_paths_answer_without_a_session(self) -> None:
        self.assertEqual({path for _, path in PUBLIC}, set(McpPlugin.PUBLIC_PATHS))
        for method, path in PUBLIC:
            with self.subTest(path=path):
                answer = self.http.request(method, path)
                self.assertNotIn(answer.status_code, (404, 405, 500))
                self.assertNotIn("Sign in to Codee", answer.text)

    def test_the_public_paths_of_a_plugin_that_is_off_are_closed(self) -> None:
        self.turn("microsoft")
        for method, path in PUBLIC:
            self.assertEqual(self.http.request(method, path).status_code, 401)

    def test_plugin_off_the_app_gets_the_same_scope(self) -> None:
        self.turn("mcp")
        scope = {"type": "http", "headers": [
            (b"x-forwarded-email", b"proxy@example.com"), (b"cookie", b"codee=1")]}
        self.assertIs(sign_in.check(scope), scope)
        self.assertEqual(self.http.get("/ping").json(), {"ui": True})

    def test_a_file_that_codee_cannot_use_closes_codee(self) -> None:
        self.sign_in()
        for text in ('{"credentials": {', "", '{"tasks_provider": "trello"}',
                     '{"coding_agent": "codex"}',
                     '{"tasks_provider": "jira", "coding_agent": "unknown"}',
                     '{"tasks_provider": "jira", "max_parallel_agents": "many"}',
                     '{"tasks_provider": "jira", "enabled_plugins": "microsoft"}',
                     '{"tasks_provider": "jira", "enabled_plugins": ["microsoft"],'
                     ' "plugin_settings": {"microsoft": null}}'):
            (self.root / "settings.json").write_text(text)
            for path in ("/", "/mcp", "/sign-in"):
                with self.subTest(text=text, path=path):
                    answer = self.http.get(path, headers=PAGE)
                    self.assertEqual(answer.status_code, 503)
                    self.assertEqual(answer.text, sign_in.CLOSED)

    def test_the_plugin_is_on_but_did_not_load(self) -> None:
        self.service.plugins = build_plugins([lambda: McpPlugin])
        self.assertEqual(self.http.get("/").text, sign_in.NOT_LOADED)
        self.assertEqual(self.http.get("/").status_code, 503)
        self.turn("mcp")
        self.assertEqual(self.http.get("/").status_code, 200)


class SignInTest(Case):
    def test_anna_comes_back_to_the_address_that_she_opened(self) -> None:
        for address in ("/skills/review?tab=runs&q=a%20b", "/a%2Fb%3Fc?x=%26",
                        "/skills?q=" + "x" * 1990):
            with self.subTest(address=address[:40]):
                done = self.sign_in(self.browser(), address)
                self.assertEqual(done.headers["location"], BASE + address)
                for cookie in done.headers.get_list("set-cookie"):
                    self.assertLess(len(cookie), 4096)
        anna = self.browser()
        target = self.sign_in(anna, "/skills/review").headers["location"]
        self.assertEqual(anna.get(target, headers=PAGE).json(), {"ui": True})

    def test_the_return_address_stays_on_codee(self) -> None:
        for address in ("//evil.example", "https://evil.example", "/\\evil.example",
                        "\\\\evil.example", "@evil.example", ".evil.example", ""):
            with self.subTest(address=address):
                sent = self.http.get("/sign-in", params={"next": address})
                state = parse_qs(urlsplit(sent.headers["location"]).query)["state"]
                done = self.back(self.http, state[0])
                self.assertTrue(
                    done.headers["location"].startswith(BASE + "/"),
                    done.headers["location"])

    def test_the_session_cookie(self) -> None:
        done = self.sign_in()
        cookie = next(item for item in done.headers.get_list("set-cookie")
                      if item.startswith(COOKIE + "="))
        for part in ("HttpOnly", "Secure", "SameSite=lax", "Path=/",
                     f"Max-Age={30 * DAY}"):
            self.assertIn(part, cookie)
        self.assertNotIn("Domain", cookie)
        self.assertEqual(list(self.http.cookies), [COOKIE])

    def test_a_refused_person_reads_the_reason_and_stays_out(self) -> None:
        cases = [({"code": "guest"},
                  "Guest &lt;b&gt;accounts&lt;/b&gt; cannot open this Codee.", False),
                 ({"code": "expired-secret"},
                  "The client secret of Codee has expired.", True),
                 ({"error": "access_denied",
                   "error_description": "Refused.\r\nTrace ID: 1"}, "Refused.", False),
                 ({"error": "access_denied"}, "access_denied", False)]
        for params, text, setup in cases:
            with self.subTest(params=params):
                http = self.browser()
                page = self.back(http, self.start(http, "/skills"), **params)
                self.assertEqual(page.status_code, 401)
                self.assertIn(f'role="alert">{text}</p>', page.text)
                self.assertEqual("codee-agent sign-in-link" in page.text, setup)
                self.assertEqual(list(http.cookies), [])
                # The next try still knows the address.
                done = self.back(http, self.click(http, page))
                self.assertEqual(done.headers["location"], BASE + "/skills")

    def test_a_sign_in_of_more_than_10_minutes(self) -> None:
        state = self.start(self.http, "/skills")
        with patch.object(sign_in.time, "time", return_value=time.time() + 601):
            late = self.back(self.http, state)
        self.assertEqual(late.status_code, 401)
        self.assertIn(sign_in.TOO_LONG, late.text)
        self.assertIn("next=%2Fskills", late.text)
        # The browser has no cookie of the sign-in any more.
        no_cookie = self.back(self.browser(), state)
        self.assertEqual(no_cookie.status_code, 401)
        self.assertIn(sign_in.TOO_LONG, no_cookie.text)

    def test_a_wrong_state_or_cookie_does_not_sign_in(self) -> None:
        state = self.start(self.http, "/")
        name = f"__Host-codee-sign-in-{state[:12]}"
        self.assertEqual(self.back(self.http, state[:12] + "x").status_code, 401)
        self.assertEqual(self.back(self.http, "ж").status_code, 401)
        for value in ("broken", "bnVsbA==", "e30="):
            page = self.browser().get(
                CALLBACK, params={"state": state, "code": "eve@example.com"},
                headers={"Cookie": f"{name}={value}"})
            self.assertEqual(page.status_code, 401)

    def test_two_tabs_can_sign_in_at_the_same_time(self) -> None:
        first = self.start(self.http, "/skills")
        second = self.start(self.http, "/memory")
        self.assertEqual(self.back(self.http, first).headers["location"],
                         BASE + "/skills")
        self.assertEqual(self.back(self.http, second).headers["location"],
                         BASE + "/memory")

    def test_settings_that_are_not_complete(self) -> None:
        save_settings(self.root, Settings(enabled_plugins=["microsoft"]))
        page = self.http.get("/sign-in")
        self.assertIn("Fill in the tenant first.", page.text)
        self.assertIn("codee-agent sign-in-link", page.text)

    def test_a_signed_in_admin_reaches_the_callback_route(self) -> None:
        self.sign_in()
        with patch.object(self.service, "complete_plugin_sign_in",
                          return_value=(True, "ok")) as complete:
            self.back(self.http, "state-of-the-test", "code")
        complete.assert_called_once_with("microsoft", "code", "state-of-the-test")


class SessionTest(Case):
    def test_the_app_gets_the_user_and_not_the_cookie(self) -> None:
        self.sign_in()
        token = self.http.cookies[COOKIE]
        self.http.get("/ping", headers=[
            ("X-Forwarded-Email", "eve@example.com"),
            ("x-forwarded-email", "eve2@example.com"),
            ("X-Codee-User", "eve@example.com"),
            ("Cookie", f"theme=dark; {COOKIE}={token}; codeemirror=1")])
        scope = self.seen[-1]
        self.assertEqual(self.users(scope), ["anna@example.com"] * 2)
        self.assertEqual(scope[USER_SCOPE_KEY], "anna@example.com")
        self.assertEqual(dict(scope["headers"])[b"cookie"],
                         b"theme=dark; codeemirror=1")
        self.assertNotIn(token, repr(scope["headers"]))

    def test_a_redirect_behind_a_proxy_stays_on_https(self) -> None:
        self.sign_in()
        http = TestClient(self.app, base_url="http://codee.example.com")
        http.get("/ping", headers={
            "Cookie": f"{COOKIE}={self.http.cookies[COOKIE]}"})
        self.assertEqual(self.seen[-1]["scheme"], "https")

    def test_mcp_and_the_chrome_panel_know_the_real_user(self) -> None:
        save_settings(self.root, Settings(
            enabled_plugins=["microsoft", "mcp", "voice"], plugin_settings={
                "microsoft": {"tenant": "t"}, "mcp": {"user_header": "X-User"}}))
        self.sign_in()
        forged = FORGED | {"X-User": "eve@example.com"}
        status = self.http.get(f"/voice/api/status?link={LINK}", headers=forged)
        self.assertIn("anna@example.com", status.text)
        redirect = "http://localhost:9999/callback"
        client = self.http.post("/mcp/oauth/register", json={
            "client_name": "Agent", "redirect_uris": [redirect]}).json()
        sent = self.http.get("/mcp/oauth/authorize", headers=forged, params={
            "client_id": client["client_id"], "response_type": "code",
            "redirect_uri": redirect, "code_challenge": "c" * 43,
            "code_challenge_method": "S256", "state": "s"})
        consent = self.http.get(sent.headers["location"], headers=forged)
        self.assertEqual(consent.status_code, 200)
        self.assertIn("anna@example.com", consent.text)
        self.assertNotIn("eve@example.com", consent.text)

    def test_the_cookie_counts_only_for_our_own_pages(self) -> None:
        self.sign_in()
        for origin, status in ((BASE, 200), ("chrome-extension://abc", 200),
                               ("https://other.example.com", 401),
                               ("http://codee.example.com", 401), ("null", 401)):
            for accept in ({}, PAGE):
                with self.subTest(origin=origin, accept=accept):
                    answer = self.http.get(
                        "/ping", headers={"Origin": origin} | accept)
                    self.assertEqual(answer.status_code, status)

    def test_a_session_ends_after_7_days_also_with_daily_use(self) -> None:
        self.sign_in()
        now = time.time()
        with patch.object(ui_sessions.time, "time") as clock:
            for day in range(1, 7):
                clock.return_value = now + day * DAY
                self.assertEqual(self.http.get("/ping").status_code, 200)
            clock.return_value = now + 7 * DAY + 1
            self.assertEqual(self.http.get("/ping").status_code, 401)
            # The browser still has the cookie: no click, no account list.
            sent = self.http.get("/skills?x=1", headers=PAGE)
            self.assertEqual(sent.status_code, 303)
            self.assertTrue(sent.headers["location"].startswith(PROVIDER))
            self.assertNotIn("prompt", sent.headers["location"])
            state = parse_qs(urlsplit(sent.headers["location"]).query)["state"][0]
            done = self.back(self.http, state)
            self.assertEqual(done.headers["location"], BASE + "/skills?x=1")
            self.assertEqual(self.http.get("/ping").status_code, 200)
            # The new sign-in also removed the row of the old session.
            with sqlite3.connect(self.root / "codee.db") as conn:
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM ui_sessions").fetchone(), (1,))

    def test_the_database_has_no_token(self) -> None:
        self.sign_in()
        token = self.http.cookies[COOKIE]
        self.assertNotIn(token.encode(), (self.root / "codee.db").read_bytes())
        with sqlite3.connect(self.root / "codee.db") as conn:
            (stored, email), = conn.execute("SELECT hash, email FROM ui_sessions")
        self.assertEqual((len(stored), email), (64, "anna@example.com"))
        # The hash itself is not a token.
        self.assertEqual(self.browser().get("/ping", headers={
            "Cookie": f"{COOKIE}={stored}"}).status_code, 401)

    def test_a_busy_database_does_not_sign_the_person_out(self) -> None:
        self.sign_in()
        database = self.root / "codee.db"
        lock = sqlite3.connect(database, isolation_level=None)
        self.addCleanup(lock.close)
        lock.execute("BEGIN EXCLUSIVE")
        with patch.object(ui_sessions, "get_db_connection",
                          lambda _: sqlite3.connect(database, timeout=0)):
            for headers in ({}, PAGE):
                answer = self.http.get("/ping", headers=headers)
                self.assertEqual(answer.status_code, 503)
                self.assertEqual(answer.text, sign_in.NO_DATABASE)
                self.assertNotIn("set-cookie", answer.headers)
        lock.execute("ROLLBACK")
        self.assertEqual(self.http.get("/ping").status_code, 200)


class SignOutTest(Case):
    def test_sign_out_ends_only_this_session(self) -> None:
        self.sign_in()
        other = self.browser()
        self.sign_in(other)
        token = self.http.cookies[COOKIE]
        self.assertEqual(self.http.post("/sign-out").status_code, 204)
        self.assertEqual(list(self.http.cookies), [])
        # The sign-in page, and not directly to the provider.
        self.assertEqual(self.http.get("/", headers=PAGE).status_code, 401)
        self.assertEqual(self.browser().get("/ping", headers={
            "Cookie": f"{COOKIE}={token}"}).status_code, 401)
        self.assertEqual(other.get("/ping").status_code, 200)

    def test_sign_out_after_the_session_ended(self) -> None:
        self.sign_in()
        with patch.object(ui_sessions.time, "time",
                          return_value=time.time() + 8 * DAY):
            self.assertEqual(self.http.post("/sign-out").status_code, 204)
            self.assertEqual(self.http.get("/", headers=PAGE).status_code, 401)

    def test_what_does_not_sign_out(self) -> None:
        self.sign_in()
        self.http.get("/sign-out", headers=PAGE)
        self.assertEqual(self.http.post("/sign-out", headers={
            "Origin": "https://other.example.com"}).status_code, 401)
        self.assertEqual(self.http.get("/ping").status_code, 200)
        self.assertEqual(self.browser().post("/sign-out").status_code, 401)


class WebsocketTest(Case):
    def connect(self, http=None, origin: str | None = BASE, **headers: str):
        if origin is not None:
            headers["Origin"] = origin
        return (http or self.http).websocket_connect(
            BASE.replace("https", "wss") + "/_event", headers=headers)

    def assert_refused(self, *args, **kwargs) -> None:
        with self.assertRaises(WebSocketDisconnect):
            with self.connect(*args, **kwargs):
                pass

    def assert_closed(self, websocket) -> None:
        """The next message closes the connection and does not reach the app."""
        before = list(self.messages)
        websocket.send_text("3")
        with self.assertRaises(WebSocketDisconnect) as caught:
            websocket.receive_text()
        self.assertEqual(caught.exception.code, 1008)
        self.assertEqual(self.messages, before)

    def test_who_can_connect(self) -> None:
        self.sign_in()
        token = self.http.cookies[COOKIE]
        self.assert_refused(self.browser())
        self.assert_refused(self.browser(), **FORGED)
        self.assert_refused(self.browser(), Cookie=f"{COOKIE}={token}x")
        for origin in (None, "", "null", "https://other.example.com",
                       "http://codee.example.com", "chrome-extension://abc"):
            with self.subTest(origin=origin):
                self.assert_refused(origin=origin)
        self.assertEqual(self.seen, [])

        with self.connect(**FORGED, **{"X-Codee-User": "eve@example.com"}) as page:
            page.send_text("event")
            self.assertEqual(page.receive_json(), ["anna@example.com"] * 2)
        scope = self.seen[-1]
        self.assertEqual(scope["scheme"], "wss")
        self.assertNotIn(token, repr(scope["headers"]))

    def test_sign_out_closes_the_open_pages_of_this_person(self) -> None:
        self.sign_in()
        boris = self.browser()
        self.back(boris, self.start(boris, "/"), "boris@example.com")
        with self.connect() as page, self.connect(boris) as other:
            page.send_text("event")
            page.receive_json()
            self.http.post("/sign-out")
            self.assert_closed(page)
            other.send_text("event")
            self.assertEqual(other.receive_json(), ["boris@example.com"] * 2)

    def test_the_session_ends_while_a_page_is_open(self) -> None:
        self.sign_in()
        with self.connect() as page:
            with patch.object(ui_sessions.time, "time",
                              return_value=time.time() + 7 * DAY + 1):
                self.assert_closed(page)

    def test_the_plugin_is_turned_on_while_a_page_is_open(self) -> None:
        self.turn("mcp")
        with self.connect(origin=None) as page:
            page.send_text("event")
            self.assertEqual(page.receive_json(), [])
            self.turn("microsoft")
            self.assert_closed(page)

    def test_the_plugin_is_turned_off_while_a_page_is_open(self) -> None:
        self.sign_in()
        with self.connect() as page:
            self.turn("mcp")
            page.send_text("event")
            self.assertEqual(page.receive_json(), [])

    def test_plugin_off_the_app_gets_the_headers_of_the_client(self) -> None:
        self.turn("mcp")
        with self.connect(origin="https://other.example.com", **FORGED) as page:
            page.send_text("event")
            # Only the header of the proxy, so the sidebar shows no user.
            self.assertEqual(page.receive_json(), ["eve@example.com"])

    def test_a_damaged_file_closes_the_connection(self) -> None:
        self.sign_in()
        with self.connect() as page:
            (self.root / "settings.json").write_text("{broken")
            self.assert_closed(page)
            self.assert_refused()
            # With this start, PAGE_SCRIPT loads the page that has the reason.
            for text in (sign_in.CLOSED, sign_in.NOT_LOADED):
                self.assertTrue(text.startswith("Codee is closed"))
            self.assertFalse(sign_in.NO_DATABASE.startswith("Codee is closed"))


class LocalhostTest(Case):
    base = "http://localhost:8501"

    def test_a_cookie_from_a_different_local_app_cannot_change_the_address(
            self) -> None:
        for address, status in (("/skills", 303), ("@evil.example", 401)):
            started = base64.urlsafe_b64encode(json.dumps({
                "state": "s" * 43, "verifier": "v", "address": address,
                "time": time.time()}).encode()).decode()
            done = self.browser().get(
                CALLBACK, params={"state": "s" * 43, "code": "anna@example.com"},
                headers={"Cookie": f"codee-sign-in-{'s' * 12}={started}"})
            self.assertEqual(done.status_code, status)

    def test_without_https_the_cookie_has_no_host_prefix(self) -> None:
        # Opened at a different address: the button goes to the configured one.
        other = TestClient(self.app, base_url="http://127.0.0.1:8501")
        page = other.get("/skills", headers=PAGE)
        done = self.back(self.http, self.click(self.http, page))
        self.assertEqual(done.headers["location"], self.base + "/skills")
        self.assertEqual(list(self.http.cookies), ["codee"])
        self.http.get("/ping")
        self.assertEqual(self.seen[-1]["scheme"], "http")
        self.assertNotIn(b"cookie", dict(self.seen[-1]["headers"]))


if __name__ == "__main__":
    unittest.main()
