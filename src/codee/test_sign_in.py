import base64
import copy
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from codee import admin_api, admin_service, sign_in
from codee.admin_service import AdminService
from codee.lib import plugins
from codee.lib.plugins import build_plugins
from codee_database import ui_sessions
from codee_files.plugin import FilesPlugin
from codee_main_context.context import (
    CodeeMainContext, Settings, read_settings, save_settings)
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
NOT_LOADED = str(plugins.SignInNotLoadedError())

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
    DISPLAY_NAME = "Microsoft sign-in"
    ENABLED_BY_DEFAULT = False
    SIGNS_IN_USERS = True

    def sign_in_url(self, settings, redirect_uri, state, code_verifier):
        if "tenant" not in settings:
            raise SignInError("Fill in the tenant first.")
        return PROVIDER + urlencode({"state": state, "redirect_uri": redirect_uri})

    def refusal(self, answer):
        if answer.startswith("AADSTS65004"):
            return "Select Accept."
        return super().refusal(answer)

    def complete_sign_in(self, settings, redirect_uri, code, code_verifier):
        if settings["tenant"] == "wrong":
            raise SignInSetupError("The tenant is wrong.")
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
        for path in ("/ping", "/chat/api/messages"):
            for headers in ({}, FORGED):
                self.assertEqual(self.http.post(
                    path, headers=headers | PAGE,
                    data={"text": "hi"}).status_code, 401)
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

    def test_plugin_off_the_app_gets_the_scope_without_our_user_header(self) -> None:
        self.turn("mcp")
        headers = [(b"x-forwarded-email", b"proxy@example.com"),
                   (b"cookie", b"codee=1")]
        scope = {"type": "http", "headers": [*headers,
                                             (b"x-codee-user", b"eve@example.com")]}
        self.assertEqual(sign_in.check(scope), {"type": "http", "headers": headers})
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
        self.sign_in()
        # None: Python raises ImportError for this module.
        with patch.dict("sys.modules", {"codee_microsoft.plugin": None}):
            self.service.plugins = build_plugins(plugins._built_in_sources())
        self.assertIn("codee_microsoft", self.service.plugins.errors[0])
        for path in [*CLOSED, *McpPlugin.PUBLIC_PATHS, "/sign-in", CALLBACK]:
            with self.subTest(path=path):
                answer = self.http.get(path, headers=PAGE)
                self.assertEqual(answer.status_code, 503)
                self.assertEqual(answer.text, NOT_LOADED)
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
        with self.connect(origin="https://other.example.com", **FORGED,
                          **{"X-Codee-User": "mallory@example.com"}) as page:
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
            for text in (sign_in.CLOSED, NOT_LOADED):
                self.assertTrue(text.startswith("Codee is closed"))
            self.assertFalse(sign_in.NO_DATABASE.startswith("Codee is closed"))


class SettingsOnTheCardCase(Case):

    def setUp(self) -> None:
        super().setUp()
        # The page has its own service, as in codee.admin.
        self.page = copy.copy(self.service)
        self.page.context = CodeeMainContext(data_dir=self.root)
        self.page.skills_dir = self.service.skills_dir = self.root / "skills"

    def file(self) -> bytes:
        return (self.root / "settings.json").read_bytes()

    def is_on(self) -> bool:
        return self.service.plugin_http_target("microsoft") is not None

    def tenant(self) -> str:
        return read_settings(self.root).plugin_settings["microsoft"]["tenant"]

    def go(self, tenant: str = "new") -> str:
        """Click the switch or "Save settings", and return the state."""
        started, url = self.page.start_sign_in_test(
            "microsoft", {"tenant": f" {tenant} "}, self.base)
        self.assertTrue(started, url)
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["prompt"], ["select_account"])
        return query["state"][0]

    def message(self, answer) -> tuple[str, str]:
        self.assertEqual(answer.status_code, 303)
        address = urlsplit(answer.headers["location"])
        self.assertEqual(address.path, "/plugins")
        query = parse_qs(address.query)
        return query["sign_in"][0], query["message"][0]

    def status(self, http) -> int:
        return http.get("/ping").status_code


class SettingsOnThePageTest(SettingsOnTheCardCase):
    """An admin turns the plugin on, saves new settings, and turns it off."""

    def test_the_plugin_turns_on_only_after_a_correct_sign_in(self) -> None:
        self.turn("mcp")
        ui_sessions.create(self.service.context, "old@example.com", DAY)
        state = self.go()
        self.assertEqual(self.tenant(), "new")
        self.assertFalse(self.is_on())

        self.assertEqual(self.message(self.back(self.http, state)), (
            "ok", "Microsoft sign-in is on. You are anna@example.com."))

        self.assertTrue(self.is_on())
        self.assertEqual(self.status(self.http), 200)
        self.assertEqual(self.users(self.seen[-1]), ["anna@example.com"] * 2)
        self.assertEqual(self.status(self.browser()), 401)
        with closing(sqlite3.connect(self.root / "codee.db")) as conn:
            self.assertEqual(conn.execute(
                "SELECT email FROM ui_sessions").fetchall(),
                [("anna@example.com",)])

    def test_a_refused_sign_in_does_not_turn_it_on(self) -> None:
        self.turn("mcp")
        for tenant, params, reason in (
                ("wrong", {}, "The tenant is wrong."),
                ("new", {"code": "guest"},
                 "Guest <b>accounts</b> cannot open this Codee."),
                ("new", {"error": "access_denied", "error_description":
                         "AADSTS65004: no"}, "Select Accept.")):
            with self.subTest(reason=reason):
                answer = self.back(self.http, self.go(tenant), **params)
                self.assertEqual(self.message(answer), ("error", reason))
                self.assertFalse(self.is_on())
                self.assertNotIn("set-cookie", answer.headers)

    def test_a_wrong_save_changes_nothing(self) -> None:
        boris = self.browser()
        self.sign_in()
        self.sign_in(boris)
        before = self.file()
        for tenant, code in (("wrong", "anna@example.com"), ("new", "guest")):
            state = self.go(tenant)
            self.assertEqual(self.file(), before)
            self.assertEqual(
                self.message(self.back(self.http, state, code))[0], "error")
            self.assertEqual(self.file(), before)
            self.assertEqual(self.status(self.http), 200)
            self.assertEqual(self.status(boris), 200)

    def test_a_correct_save_ends_all_other_sessions(self) -> None:
        boris = self.browser()
        self.sign_in()
        for tenant in ("new", "new"):  # The second save has no change.
            self.sign_in(boris)
            boris_before = self.status(boris)
            self.assertEqual(
                self.message(self.back(self.http, self.go(tenant)))[0], "ok")
            self.assertEqual(self.tenant(), "new")
            self.assertEqual(self.status(self.http), 200)
            self.assertEqual((boris_before, self.status(boris)), (200, 401))
            boris = self.browser()

    def test_a_different_card_saves_after_that(self) -> None:
        self.turn("mcp")
        self.back(self.http, self.go())
        self.page.save_plugin_settings("files", {"container": "c"})
        self.assertTrue(self.is_on())
        self.assertEqual(self.tenant(), "new")

    def test_codee_restarted_during_the_sign_in(self) -> None:
        self.sign_in()
        before, state = self.file(), self.go()
        admin_service._settings_in_test.clear()
        self.assertEqual(self.message(self.back(self.http, state)), (
            "error",
            "Codee restarted during the sign-in. Save the settings again."))
        self.assertEqual(self.file(), before)

        # While the plugin is off, the file has the values of the admin.
        self.turn("mcp")
        state = self.go()
        admin_service._settings_in_test.clear()
        self.assertEqual(self.message(self.back(self.http, state))[0], "ok")
        self.assertEqual(self.tenant(), "new")

    def test_a_stranger_cannot_finish_a_test(self) -> None:
        self.sign_in()
        before, state = self.file(), self.go()
        self.assertEqual(self.back(self.browser(), state).status_code, 401)
        self.assertEqual(self.file(), before)

    def test_an_older_test_ends_when_the_plugin_turns_on_or_off(self) -> None:
        self.turn("mcp")
        stranger = self.go("stranger")
        self.back(self.http, self.go())
        before = self.file()
        self.assertEqual(self.message(self.back(self.http, stranger)), (
            "error", admin_service.SIGN_IN_USED))
        self.assertEqual(self.file(), before)

        state = self.go("later")
        self.page.turn_off_sign_in("microsoft")
        self.assertEqual(self.message(self.back(self.http, state)), (
            "error", admin_service.SIGN_IN_USED))
        self.assertFalse(self.is_on())

    def test_turn_off_ends_all_sessions_and_keeps_the_values(self) -> None:
        self.sign_in()
        self.page.turn_off_sign_in("microsoft")
        self.assertFalse(self.is_on())
        self.assertEqual(self.tenant(), "t")
        self.assertEqual(self.status(self.browser()), 200)
        self.turn("microsoft")
        self.assertEqual(self.status(self.http), 401)

    def test_an_address_where_nobody_could_sign_in(self) -> None:
        https = ("The address of this Codee is {}. Microsoft sign-in needs HTTPS. "
                 "Set CODEE_ADMIN_BASE_URL to the HTTPS address and restart Codee.")
        other = ("Open Codee at {} to do this. If its address is different, set "
                 "CODEE_ADMIN_BASE_URL and restart Codee.")
        for base, page, problem in (
                ("http://codee.example.com", "http://codee.example.com", https),
                ("http://127.0.0.1:8501", "http://127.0.0.1:8501", https),
                ("http://localhost.example.com", "http://localhost.example.com",
                 https),
                ("http://localhost:8501", "http://127.0.0.1:8501", other),
                (BASE, "http://localhost:8501", other), (BASE, "", other),
                ("http://localhost:8501", "http://localhost:8501", ""),
                ("https://Codee.Example.com/", BASE, "")):
            for on in (["mcp"], ["microsoft"]):
                with self.subTest(base=base, page=page, on=on), \
                        patch.dict("os.environ", {"CODEE_ADMIN_BASE_URL": base}):
                    self.turn(*on)
                    started, text = self.page.start_sign_in_test(
                        "microsoft", {"tenant": "new"}, page)
                    self.assertEqual(started, not problem)
                    if problem:
                        self.assertEqual(text, problem.format(base))
                    self.assertEqual(self.is_on(), on == ["microsoft"])

    def test_settings_that_are_not_complete_do_not_start(self) -> None:
        self.assertEqual(
            self.page.start_sign_in_test("microsoft", {}, self.base),
            (False, "Fill in the tenant first."))
        self.assertFalse(self.page.start_sign_in_test("mcp", {}, self.base)[0])


class LinkTest(SettingsOnTheCardCase):
    """The link that ``codee-agent sign-in-link`` prints."""

    def link(self) -> str:
        return "/sign-in/link?token=" + ui_sessions.create(
            self.service.context, "local", 600, ui_sessions.LINK)

    def open(self, http, link: str):
        return http.get(link, headers=PAGE)

    def assert_ended(self, answer) -> None:
        self.assertEqual(answer.status_code, 401)
        self.assertIn(sign_in.LINK_ENDED, answer.text)
        self.assertIn("uv run codee-agent sign-in-link", answer.text)
        self.assertNotIn("set-cookie", answer.headers)

    def test_the_link_works_one_time(self) -> None:
        link = self.link()
        with self.assertLogs(sign_in.log, "WARNING") as logs:
            done = self.open(self.http, link)
        self.assertEqual(done.status_code, 303)
        self.assertEqual(done.headers["location"], BASE + "/plugins")
        self.assertIn("Max-Age=3600", done.headers["set-cookie"])
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(link.partition("=")[2], logs.output[0])
        self.assertEqual(self.status(self.http), 200)
        self.assertEqual(self.users(self.seen[-1]), ["local", "local"])
        eve = self.browser()
        self.assert_ended(self.open(eve, link))
        self.assertEqual(self.status(eve), 401)
        self.assertEqual(self.status(self.http), 200)

    def test_the_times(self) -> None:
        early, late = self.link(), self.link()
        now = time.time()
        with patch.object(ui_sessions.time, "time") as clock:
            clock.return_value = now + 9 * 60
            self.assertEqual(self.open(self.http, early).status_code, 303)
            # Sent by hand: the browser itself drops the cookie after 1 hour.
            cookie = {"Cookie": f"{COOKIE}={self.http.cookies[COOKIE]}"}
            clock.return_value = now + 11 * 60
            self.assert_ended(self.open(self.browser(), late))
            for seconds, status in ((3599, 200), (3601, 401)):
                clock.return_value = now + 9 * 60 + seconds
                self.assertEqual(self.browser().get(
                    "/ping", headers=cookie).status_code, status)

    def test_a_link_is_not_a_session_and_a_session_is_not_a_link(self) -> None:
        link = self.link()
        token = link.partition("=")[2]
        self.assertEqual(self.browser().get("/ping", headers={
            "Cookie": f"{COOKIE}={token}"}).status_code, 401)
        self.sign_in()
        session = self.http.cookies[COOKIE]
        for wrong in (session, "", "x", ui_sessions._hash(token)):
            self.assert_ended(self.open(
                self.browser(), f"/sign-in/link?token={wrong}"))
        # None of these, and no HEAD request, used the link.
        self.assertEqual(self.http.head(link).status_code, 200)
        self.assertEqual(self.open(self.browser(), link).status_code, 303)

    def test_an_admin_corrects_an_expired_secret(self) -> None:
        page = self.back(self.http, self.start(self.http, "/"), "expired-secret")
        self.assertIn("sign-in-link", page.text)
        self.open(self.http, self.link())
        unused = self.link()
        result = self.message(self.back(self.http, self.go("new")))
        self.assertEqual(result, (
            "ok", "Microsoft sign-in is on. You are anna@example.com."))
        self.assertEqual(self.tenant(), "new")
        self.http.get("/ping")
        self.assertEqual(self.users(self.seen[-1]), ["anna@example.com"] * 2)
        # All old sessions and links end after a save.
        self.assert_ended(self.open(self.browser(), unused))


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
