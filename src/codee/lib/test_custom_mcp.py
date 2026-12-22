"""The sign-in to remote MCP servers and what an agent run gets, against a real
MCP server with a small OAuth server in the same process."""
import base64
import hashlib
import json
import logging
import socket
import threading
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import uvicorn
from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse

from codee.lib import custom_mcp, mcp_oauth
from codee.lib.mcp_oauth import McpAuthError, McpAuthRefused
from codee_agent_claude_code.provider import ClaudeCodeAgent
from codee_agent_codex.provider import CodexAgent
from codee_agent_github_copilot.provider import GitHubCopilotAgent
from codee_agent_opencode.provider import _environment
from codee_database import custom_mcp_servers as store
from codee_main_context.context import CodeeMainContext, Settings

CODEE = "http://localhost:8501"


class Remote:
    """The MCP server, its OAuth server, and what they saw."""

    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.url = f"{self.base}/mcp"
        mcp = MCPServer("remote")
        mcp.tool(name="first")(lambda: "a")
        mcp.tool(name="second")(lambda: "b")
        self.mcp_app = mcp.streamable_http_app()
        self.reset()

    def reset(self) -> None:
        self.metadata: dict = {}
        self.clients: list[dict] = []
        self.challenges: dict[str, str] = {}
        self.valid: set[str] = set()
        self.refresh_token = ""
        self.refreshes = 0
        # The status of the next answers of /token, 0 for a normal one.
        self.token_status = 0
        self.issued = 0
        # What the next answers of /token have more, or None to leave one out.
        self.token_answer: dict = {}

    def tokens(self) -> JSONResponse:
        self.issued += 1
        access = f"access-{self.issued}"
        self.valid.add(f"Bearer {access}")
        self.refresh_token = f"refresh-{self.issued}"
        answer = {"access_token": access, "token_type": "Bearer",
                  "refresh_token": self.refresh_token, "expires_in": 3600,
                  **self.token_answer}
        return JSONResponse({key: value for key, value in answer.items()
                             if value is not None})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.mcp_app(scope, receive, send)
        request = Request(scope, receive)
        if scope["path"] != "/mcp":
            response = await self.answer(request)
        elif request.headers.get("authorization") not in self.valid \
                and request.headers.get("x-api-key") != "right":
            response = JSONResponse({}, 401, headers={
                "WWW-Authenticate": 'Bearer resource_metadata="'
                f'{self.base}/.well-known/oauth-protected-resource/mcp"'})
        else:
            return await self.mcp_app(scope, receive, send)
        await response(scope, receive, send)

    async def answer(self, request: Request) -> JSONResponse:
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return JSONResponse({"resource": self.url,
                                 "authorization_servers": [self.base]})
        if path == "/.well-known/oauth-authorization-server":
            return JSONResponse({
                "issuer": self.base,
                "authorization_endpoint": f"{self.base}/authorize",
                "token_endpoint": f"{self.base}/token",
                "registration_endpoint": f"{self.base}/register",
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": ["platform"], **self.metadata})
        if path == "/register":
            self.clients.append(await request.json())
            return JSONResponse({"client_id": f"client-{len(self.clients)}"}, 201)
        if path == "/token":
            form = await request.form()
            if self.token_status:
                # A bad server that repeats what it got.
                return JSONResponse(
                    {"error": "invalid_grant" if self.token_status == 400
                     else dict(form).get("refresh_token", form.get("code")),
                     "error_description": f"no: {dict(form)}"},
                    self.token_status)
            if form["grant_type"] == "refresh_token":
                self.refreshes += 1
                if form["refresh_token"] != self.refresh_token:
                    return JSONResponse({"error": "invalid_grant"}, 400)
                return self.tokens()
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
            if self.challenges.pop(form["code"], None) != challenge:
                return JSONResponse({"error": "invalid_grant"}, 400)
            return self.tokens()
        return JSONResponse({}, 404)

    def approve(self, url: str) -> dict[str, str]:
        """What the person does in the browser. Returns the callback's query."""
        query = {key: values[0] for key, values
                 in parse_qs(urlsplit(url).query).items()}
        self.challenges["the-code"] = query["code_challenge"]
        return {"code": "the-code", "state": query["state"]}


@pytest.fixture(scope="module")
def running():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    remote = Remote(port)
    server = uvicorn.Server(uvicorn.Config(
        remote, port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield remote
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def remote(running):
    running.reset()
    return running


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEE_DATA_DIR", raising=False)
    (tmp_path / ".codee").mkdir()
    return CodeeMainContext(data_dir=tmp_path / ".codee")


def _save(context, url, auth=store.OAUTH, name="tower", server_id=None, **form):
    return custom_mcp.save_server(context, context.data_dir.parent, server_id,
                                  name, url, auth, **form)


def _sign_in(context, remote, server_id: int) -> None:
    answer = remote.approve(custom_mcp.start_sign_in(context, server_id, CODEE))
    custom_mcp.complete_sign_in(context, server_id, **answer, issuer=None)


@pytest.fixture
def tower(context, remote):
    """A server with a complete sign-in."""
    server = _save(context, remote.url)
    assert server.needs_sign_in
    _sign_in(context, remote, server.id)
    return store.get(context, server.id)


def _age(context, server_id: int, seconds: float) -> None:
    server = store.get(context, server_id)
    assert store.replace_secret(context, server, {
        **server.secret, "expires_at": time.time() + seconds})


def _runs(context) -> dict:
    return custom_mcp.run_servers(context.data_dir.parent)


def test_sign_in_registers_codee_and_an_agent_gets_the_token(
        context, remote, tower):
    assert remote.clients == [{
        "client_name": "Codee",
        "redirect_uris": [f"{CODEE}/api/oauth/mcp/{tower.id}/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
        "scope": "platform"}]
    assert not tower.needs_sign_in
    assert _runs(context) == {"tower": {
        "url": remote.url, "headers": {"Authorization": "Bearer access-1"}}}
    assert custom_mcp.test_server(context, tower.id) == 2


def test_the_authorization_address_has_pkce_and_the_resource(context, remote):
    server = _save(context, remote.url)
    url = custom_mcp.start_sign_in(context, server.id, CODEE)
    query = parse_qs(urlsplit(url).query)
    assert url.startswith(f"{remote.base}/authorize?")
    assert query["code_challenge_method"] == ["S256"]
    assert query["resource"] == [remote.url]
    assert query["scope"] == ["platform"]


def test_nothing_secret_is_readable_in_the_data_directory(context, tower):
    _save(context, tower.url, auth=store.HEADER, name="docs",
          header="X-Api-Key", value="right")
    custom_mcp.start_sign_in(context, tower.id, CODEE)
    key = context.data_dir / store.KEY_FILE
    assert key.stat().st_mode & 0o077 == 0
    for path in context.data_dir.iterdir():
        data = path.read_bytes()
        assert b"access-1" not in data and b"refresh-1" not in data
        assert b"right" not in data
    assert "access-1" not in repr(tower)


def test_a_callback_works_one_time_and_for_its_own_server_only(context, remote):
    first = _save(context, remote.url)
    other = _save(context, remote.url, name="other")
    answer = remote.approve(custom_mcp.start_sign_in(context, first.id, CODEE))
    with pytest.raises(McpAuthError, match="already used"):
        custom_mcp.complete_sign_in(context, other.id, **answer, issuer=None)
    with pytest.raises(McpAuthError, match="already used"):
        custom_mcp.complete_sign_in(context, first.id, **answer, issuer=None)


def test_an_answer_from_another_sign_in_server_is_refused(context, remote):
    server = _save(context, remote.url)
    answer = remote.approve(custom_mcp.start_sign_in(context, server.id, CODEE))
    with pytest.raises(McpAuthError, match="different sign-in server"):
        custom_mcp.complete_sign_in(context, server.id, **answer,
                                    issuer="https://evil.example")
    assert store.get(context, server.id).needs_sign_in


def test_an_expired_token_is_renewed_one_time_for_parallel_runs(
        context, remote, tower):
    _age(context, tower.id, -1)
    results = []
    threads = [threading.Thread(target=lambda: results.append(_runs(context)))
               for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert remote.refreshes == 1
    assert [run["tower"]["headers"]["Authorization"] for run in results] \
        == ["Bearer access-2"] * 5


def test_a_token_is_renewed_after_half_of_its_life(context, remote, tower):
    _age(context, tower.id, 1900)
    _runs(context)
    assert remote.refreshes == 0
    _age(context, tower.id, 1700)
    _runs(context)
    assert remote.refreshes == 1


def test_a_refused_renewal_asks_for_a_sign_in(context, remote, tower):
    _age(context, tower.id, -1)
    remote.token_status = 400
    assert _runs(context) == {}
    assert store.get(context, tower.id).needs_sign_in
    remote.token_status = 0
    _sign_in(context, remote, tower.id)
    assert "tower" in _runs(context)


def test_a_broken_token_server_does_not_end_the_sign_in(context, remote, tower):
    remote.token_status = 503
    # The token still works, so the agent gets it, but the page says that the
    # renewal failed. The next run tries again.
    _age(context, tower.id, 60)
    for _ in range(2):
        assert _runs(context)["tower"]["headers"]["Authorization"] \
            == "Bearer access-1"
        assert store.get(context, tower.id).needs_sign_in
    assert custom_mcp.test_server(context, tower.id) == 2
    assert store.get(context, tower.id).needs_sign_in
    remote.token_status = 0
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-2"
    assert not store.get(context, tower.id).needs_sign_in

    remote.token_status = 503
    _age(context, tower.id, -1)
    for _ in range(2):
        assert _runs(context) == {}
        failed = store.get(context, tower.id)
        assert failed.needs_sign_in and failed.has_token
    remote.token_status = 0
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-3"
    assert not store.get(context, tower.id).needs_sign_in


@pytest.mark.parametrize("slow", ["tower", "second"])
def test_a_token_that_ends_during_a_slow_renewal_is_not_given_to_the_agent(
        context, remote, tower, slow):
    second = _save(context, remote.url, name="second")
    _sign_in(context, remote, second.id)
    tokens = {"tower": "access-1", "second": "access-2"}
    now = time.time()
    _age(context, tower.id, 5)
    _age(context, second.id, 60)

    def refresh(secret):
        nonlocal now
        if secret["access_token"] == tokens[slow]:
            now += 6  # More than the time left on the token of "tower".
        raise McpAuthError("HTTP 503")

    with patch.object(mcp_oauth, "refresh", refresh), \
            patch.object(time, "time", lambda: now):
        assert list(_runs(context)) == ["second"]
    failed = store.get(context, tower.id)
    assert failed.needs_sign_in and failed.has_token


def test_a_token_that_codee_cannot_renew_needs_a_sign_in_at_its_end(
        context, tower):
    store.replace_secret(context, tower, {
        **tower.secret, "refresh_token": "", "expires_at": time.time() + 60})
    assert "tower" in _runs(context)
    assert not store.get(context, tower.id).needs_sign_in
    _age(context, tower.id, -1)
    assert store.get(context, tower.id).needs_sign_in


@pytest.mark.parametrize("lifetime", [0, "0", -5])
def test_a_token_that_is_over_at_once_and_has_no_renewal_is_refused(
        context, remote, tower, lifetime):
    remote.token_answer = {"expires_in": lifetime, "refresh_token": None}
    new = _save(context, remote.url, name="new")
    for server in (new, tower):
        with pytest.raises(McpAuthError, match="already over"):
            _sign_in(context, remote, server.id)
    assert store.get(context, new.id).needs_sign_in
    # The sign-in from before still works.
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-1"


def test_a_token_that_is_over_at_once_is_renewed_before_a_run(context, remote):
    remote.token_answer = {"expires_in": 0}
    server = _save(context, remote.url)
    _sign_in(context, remote, server.id)
    # The renewed token is over too: no agent gets it, and the page says so.
    # Its new refresh token stays, so the next run can try again.
    for refreshes in (1, 2):
        assert _runs(context) == {}
        assert remote.refreshes == refreshes
        assert store.get(context, server.id).needs_sign_in
    with pytest.raises(McpAuthError, match="already over"):
        custom_mcp.test_server(context, server.id)
    remote.token_answer = {}
    assert "tower" in _runs(context)
    assert not store.get(context, server.id).needs_sign_in


@pytest.mark.parametrize("refresh_token, days, refreshes", [
    (None, 10_000, 0), ("refresh-1", 0.03, 1)])
def test_a_token_with_no_lifetime(
        context, remote, refresh_token, days, refreshes):
    """It has no end if Codee cannot renew it, and an hour if Codee can."""
    remote.token_answer = {"expires_in": None, "refresh_token": refresh_token}
    server = _save(context, remote.url)
    _sign_in(context, remote, server.id)
    assert "tower" in _runs(context) and remote.refreshes == 0
    later = time.time() + days * 24 * 60 * 60
    with patch.object(time, "time", lambda: later):
        assert "tower" in _runs(context)
        assert not store.get(context, server.id).needs_sign_in
    assert remote.refreshes == refreshes


def test_a_lost_key_file_asks_for_the_secrets_again(context, remote, tower):
    form = {"auth": store.HEADER, "name": "docs", "header": "X-Api-Key"}
    docs = _save(context, remote.url, value="right", **form)
    assert not docs.needs_sign_in
    (context.data_dir / store.KEY_FILE).unlink()
    assert _runs(context) == {}
    assert store.get(context, tower.id).needs_sign_in
    assert store.get(context, docs.id).needs_sign_in
    with pytest.raises(McpAuthError, match="Enter the value"):
        _save(context, remote.url, server_id=docs.id, **form)
    docs = _save(context, remote.url, server_id=docs.id, value="right", **form)
    assert not docs.needs_sign_in
    assert _runs(context)["docs"]["headers"] == {"X-Api-Key": "right"}


def test_a_token_that_was_refused_waits_for_a_renewal(context, remote, tower):
    remote.valid.clear()
    remote.token_status = 503
    with pytest.raises(McpAuthError, match="HTTP 503"):
        custom_mcp.test_server(context, tower.id)
    assert store.get(context, tower.id).needs_sign_in
    # Its time is not over, but an agent must not get it.
    assert _runs(context) == {}
    remote.token_status = 0
    assert custom_mcp.test_server(context, tower.id) == 2
    assert not store.get(context, tower.id).needs_sign_in


@pytest.mark.parametrize("status", [400, 503])
def test_a_secret_in_an_answer_is_not_in_the_log(
        context, remote, tower, status, caplog, monkeypatch):
    monkeypatch.setattr(custom_mcp.log, "propagate", True)
    monkeypatch.setattr(logging.getLogger("codee"), "propagate", True)
    remote.token_status = status
    _age(context, tower.id, 60)
    _runs(context)
    if status == 503:
        _age(context, tower.id, -1)
        _runs(context)
    assert f"HTTP {status}" in caplog.text
    assert "refresh-1" not in caplog.text and "access-1" not in caplog.text

    answer = remote.approve(custom_mcp.start_sign_in(context, tower.id, CODEE))
    with pytest.raises(McpAuthError, match=f"HTTP {status}") as error:
        custom_mcp.complete_sign_in(context, tower.id, **answer, issuer=None)
    assert "the-code" not in str(error.value)


def test_the_test_renews_a_token_that_the_server_ended(context, remote, tower):
    remote.valid.clear()
    assert custom_mcp.test_server(context, tower.id) == 2
    assert remote.refreshes == 1
    remote.valid.clear()
    remote.token_status = 400
    with pytest.raises(McpAuthRefused, match="Sign in again"):
        custom_mcp.test_server(context, tower.id)
    assert store.get(context, tower.id).needs_sign_in


def test_turn_off_and_delete_remove_the_server_from_the_next_run(
        context, tower):
    store.set_enabled(context, tower.id, False)
    assert _runs(context) == {}
    store.set_enabled(context, tower.id, True)
    assert "tower" in _runs(context)
    custom_mcp.delete_server(context, tower.id)
    assert _runs(context) == {}
    assert store.servers(context) == []


def test_a_renewal_does_not_bring_a_deleted_server_back(context, remote, tower):
    _age(context, tower.id, -1)
    server = store.get(context, tower.id)
    real = mcp_oauth.refresh

    def refresh(secret):
        custom_mcp.delete_server(context, tower.id)
        return real(secret)

    with patch.object(mcp_oauth, "refresh", refresh), \
            pytest.raises(McpAuthError, match="changed or deleted"):
        custom_mcp.with_fresh_token(context, server)
    assert store.servers(context) == []


def _to_header(context, remote, server_id: int) -> None:
    _save(context, remote.url, auth=store.HEADER, server_id=server_id,
          header="X-Api-Key", value="right")


def test_a_run_does_not_send_the_token_of_a_new_address_to_the_old_one(
        context, remote, tower):
    _age(context, tower.id, -1)
    old = store.get(context, tower.id)
    # Between the start of the run and its renewal: a new address, a sign-in.
    store.update(context, old, "tower", "https://b.example/mcp",
                 store.OAUTH, {**old.secret, "access_token": "for-b",
                               "expires_at": 0})
    with patch.object(store, "servers", return_value=[old]):
        assert _runs(context) == {}
    assert _runs(context)["tower"] == {
        "url": "https://b.example/mcp",
        "headers": {"Authorization": "Bearer for-b"}}


@pytest.mark.parametrize("change", [
    lambda context, remote, id: store.set_enabled(context, id, False),
    _to_header, lambda context, remote, id: custom_mcp.delete_server(
        context, id)])
def test_a_run_leaves_out_a_server_that_changed_before_the_renewal(
        context, remote, tower, change):
    _age(context, tower.id, -1)
    old = store.get(context, tower.id)
    change(context, remote, tower.id)
    with patch.object(store, "servers", return_value=[old]):
        assert _runs(context) == {}
    assert remote.refreshes == 0


@pytest.mark.parametrize("status", [0, 400, 503])
def test_an_edit_during_a_renewal_keeps_the_new_secret(
        context, remote, tower, status):
    _age(context, tower.id, -1)
    real = mcp_oauth.refresh

    def refresh(secret):
        _to_header(context, remote, tower.id)
        remote.token_status = status
        return real(secret)

    with patch.object(mcp_oauth, "refresh", refresh), \
            pytest.raises(McpAuthError):
        custom_mcp.test_server(context, tower.id)
    assert store.get(context, tower.id).secret == {
        "header": "X-Api-Key", "value": "right"}


def test_a_late_refusal_of_a_test_keeps_the_new_secret(context, remote, tower):
    calls = []

    def list_tools(url, headers):
        calls.append(headers)
        if len(calls) == 2:
            store.update(context, store.get(context, tower.id), "tower", url,
                         store.HEADER, {"header": "X-Api-Key", "value": "right"})
        raise McpAuthRefused("no")

    with patch.object(custom_mcp, "_list_tools", list_tools), \
            pytest.raises(McpAuthRefused):
        custom_mcp.test_server(context, tower.id)
    assert len(calls) == 2
    assert store.get(context, tower.id).secret["value"] == "right"


def test_an_edit_during_the_code_exchange_keeps_the_new_secret(
        context, remote, tower):
    answer = remote.approve(custom_mcp.start_sign_in(context, tower.id, CODEE))
    real = mcp_oauth.exchange_code

    def exchange_code(*args):
        _to_header(context, remote, tower.id)
        return real(*args)

    with patch.object(mcp_oauth, "exchange_code", exchange_code), \
            pytest.raises(McpAuthError, match="changed during the sign-in"):
        custom_mcp.complete_sign_in(context, tower.id, **answer, issuer=None)
    assert store.get(context, tower.id).secret["value"] == "right"


@pytest.mark.parametrize("renewed", [False, True])
def test_a_slow_sign_in_does_not_replace_a_newer_one(
        context, remote, tower, renewed):
    """The server of ``tower`` has access-1, the slow sign-in gets access-2."""
    slow = remote.approve(custom_mcp.start_sign_in(context, tower.id, CODEE))
    real = mcp_oauth.exchange_code

    def exchange_code(*args):
        tokens = real(*args)
        with patch.object(mcp_oauth, "exchange_code", real):
            _sign_in(context, remote, tower.id)
        if renewed:
            _age(context, tower.id, -1)
            _runs(context)
        return tokens

    with patch.object(mcp_oauth, "exchange_code", exchange_code), \
            pytest.raises(McpAuthError, match="newer sign-in"):
        custom_mcp.complete_sign_in(context, tower.id, **slow, issuer=None)
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == ("Bearer access-4" if renewed else "Bearer access-3")


@pytest.mark.parametrize("lost", [
    "refused renewal", "refused in the test", "refused after a renewal",
    "ended with no renewal", "address changed and back", "key file lost"])
def test_a_slow_sign_in_does_not_replace_a_newer_one_that_lost_its_tokens(
        context, remote, tower, lost):
    slow = remote.approve(custom_mcp.start_sign_in(context, tower.id, CODEE))
    real = mcp_oauth.exchange_code

    def lose_the_tokens():
        if lost == "refused renewal":
            remote.token_status = 400
            _age(context, tower.id, -1)
            _runs(context)
        elif lost == "refused in the test":
            remote.valid.clear()
            remote.token_status = 400
            with pytest.raises(McpAuthRefused):
                custom_mcp.test_server(context, tower.id)
        elif lost == "refused after a renewal":
            with patch.object(custom_mcp, "_list_tools",
                              side_effect=McpAuthRefused("no")), \
                    pytest.raises(McpAuthRefused):
                custom_mcp.test_server(context, tower.id)
        elif lost == "ended with no renewal":
            newer = store.get(context, tower.id)
            store.replace_secret(context, newer, {
                **newer.secret, "refresh_token": None, "expires_at": 1})
            _runs(context)
        elif lost == "address changed and back":
            _save(context, "https://b.example/mcp", server_id=tower.id)
            _save(context, remote.url, server_id=tower.id)
        else:
            (context.data_dir / store.KEY_FILE).unlink()

    def exchange_code(*args):
        tokens = real(*args)
        with patch.object(mcp_oauth, "exchange_code", real):
            _sign_in(context, remote, tower.id)
        lose_the_tokens()
        assert not store.get(context, tower.id).has_token
        return tokens

    with patch.object(mcp_oauth, "exchange_code", exchange_code), \
            pytest.raises(McpAuthError, match="newer sign-in"):
        custom_mcp.complete_sign_in(context, tower.id, **slow, issuer=None)
    assert _runs(context) == {}
    assert store.get(context, tower.id).needs_sign_in
    # A sign-in that a person starts now is the newest one.
    remote.token_status = 0
    _sign_in(context, remote, tower.id)
    assert "tower" in _runs(context)


def test_an_old_sign_in_tab_does_not_replace_a_newer_sign_in(context, remote):
    server = _save(context, remote.url)
    old_tab = custom_mcp.start_sign_in(context, server.id, CODEE)
    _sign_in(context, remote, server.id)
    with pytest.raises(McpAuthError, match="newer sign-in"):
        custom_mcp.complete_sign_in(
            context, server.id, **remote.approve(old_tab), issuer=None)
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-1"


def test_the_newer_sign_in_replaces_one_that_ends_during_it(
        context, remote, tower):
    older = custom_mcp.start_sign_in(context, tower.id, CODEE)
    newer = remote.approve(custom_mcp.start_sign_in(context, tower.id, CODEE))
    real = mcp_oauth.exchange_code

    def exchange_code(*args):
        tokens = real(*args)
        with patch.object(mcp_oauth, "exchange_code", real):
            custom_mcp.complete_sign_in(
                context, tower.id, **remote.approve(older), issuer=None)
        return tokens

    with patch.object(mcp_oauth, "exchange_code", exchange_code):
        custom_mcp.complete_sign_in(context, tower.id, **newer, issuer=None)
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-2"


def test_a_new_sign_in_works_after_the_clock_was_set_back(
        context, remote, tower):
    earlier = time.time() - 60
    with patch.object(time, "time", lambda: earlier):
        _sign_in(context, remote, tower.id)
        assert _runs(context)["tower"]["headers"]["Authorization"] \
            == "Bearer access-2"


@pytest.mark.parametrize("clock", ["stopped", "set back"])
def test_the_order_of_sign_ins_does_not_come_from_the_clock(
        context, remote, tower, clock):
    now = time.time() if clock == "stopped" else time.time() - 60
    with patch.object(time, "time", lambda: now):
        older = custom_mcp.start_sign_in(context, tower.id, CODEE)
        _sign_in(context, remote, tower.id)
        with pytest.raises(McpAuthError, match="newer sign-in"):
            custom_mcp.complete_sign_in(
                context, tower.id, **remote.approve(older), issuer=None)
        assert _runs(context)["tower"]["headers"]["Authorization"] \
            == "Bearer access-2"


def test_a_sign_in_that_starts_slowly_is_still_the_older_one(
        context, remote, tower):
    real = mcp_oauth.discover

    def discover(url):
        with patch.object(mcp_oauth, "discover", real):
            _sign_in(context, remote, tower.id)
        return real(url)

    with patch.object(mcp_oauth, "discover", discover):
        older = custom_mcp.start_sign_in(context, tower.id, CODEE)
    with pytest.raises(McpAuthError, match="newer sign-in"):
        custom_mcp.complete_sign_in(
            context, tower.id, **remote.approve(older), issuer=None)
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-2"


@pytest.mark.parametrize("change", [
    {"value": "new"}, {"value": "new", "header": "X-New"},
    {"auth": store.OAUTH}, {"auth": store.NO_AUTH},
    {"url": "https://b.example/mcp", "value": "new"}, None])
@pytest.mark.parametrize("form", [{}, {"value": "mine"}])
def test_a_slow_edit_does_not_undo_an_edit_that_came_later(
        context, form, change):
    """The test of the server takes up to 30 seconds. ``change`` None: deleted."""
    key = {"url": "https://a.example/mcp", "auth": store.HEADER,
           "header": "X-Api-Key"}
    with patch.object(custom_mcp, "_list_tools", return_value=1):
        server = _save(context, **key, value="old")

    def list_tools(url, headers):
        with patch.object(custom_mcp, "_list_tools", return_value=1):
            if change is None:
                custom_mcp.delete_server(context, server.id)
            else:
                _save(context, **{**key, **change}, server_id=server.id)
        later.extend(store.servers(context))
        return 1

    later = []
    with patch.object(custom_mcp, "_list_tools", list_tools), \
            pytest.raises(McpAuthError, match="changed or deleted"):
        _save(context, **{**key, **form}, name="renamed", server_id=server.id)
    assert store.servers(context) == later
    if change is None:
        return
    # The person tries again: the new name comes with the later secret.
    with patch.object(custom_mcp, "_list_tools", return_value=1):
        again = _save(context, **{**key, **change, "value": ""},
                      name="renamed", server_id=server.id)
    assert (again.name, again.secret) == ("renamed", later[0].secret)


def test_an_edit_that_keeps_the_secret_needs_the_same_address(context, tower):
    assert not store.update(context, tower, "tower", "https://b.example",
                            store.OAUTH, None)
    assert store.get(context, tower.id) == tower


def test_a_new_address_drops_the_tokens_and_a_new_name_keeps_them(
        context, remote, tower):
    renamed = _save(context, remote.url, name="trust", server_id=tower.id)
    assert renamed.secret == tower.secret
    moved = _save(context, "https://other.example/mcp", name="trust",
                  server_id=tower.id)
    assert moved.needs_sign_in and moved.secret == {}


def test_a_header_server_must_answer_before_it_is_stored(context, remote):
    with pytest.raises(McpAuthRefused, match="refused the sign-in"):
        _save(context, remote.url, auth=store.HEADER, header="X-Api-Key",
              value="wrong")
    assert store.servers(context) == []
    server = _save(context, remote.url, auth=store.HEADER, header="X-Api-Key",
                   value="right")
    assert _runs(context)["tower"]["headers"] == {"X-Api-Key": "right"}
    # The page never gets the value, so an edit without one keeps it.
    assert _save(context, remote.url, auth=store.HEADER, name="new",
                 server_id=server.id, header="X-Api-Key").secret == server.secret
    with pytest.raises(McpAuthError, match="Enter the value"):
        _save(context, remote.url + "/", auth=store.HEADER,
              server_id=server.id, header="X-Api-Key")


@pytest.mark.parametrize("form, reason", [
    ({"name": "two words"}, "letters, digits"),
    ({"name": "TOWER"}, "already exists"),
    ({"name": "jira"}, "mcp.json"),
    ({"url": "example.com/mcp"}, "full address"),
    ({"url": "javascript:alert(1)"}, "full address"),
    ({"url": "https://example.com/${HOME}"}, "full address"),
    ({"url": "https://me:pw@example.com/mcp"}, "password"),
])
def test_a_wrong_form_is_refused(context, tower, form, reason):
    (context.data_dir.parent / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"jira": {"command": "uvx"}}}))
    with pytest.raises(McpAuthError, match=reason):
        _save(context, **{"url": tower.url, "name": "free", **form})


@pytest.mark.parametrize("metadata, reason", [
    ({"registration_endpoint": None}, "register itself"),
    ({"issuer": "https://evil.example"}, "says it is"),
    ({"code_challenge_methods_supported": ["plain"]}, "PKCE"),
    ({"token_endpoint_auth_methods_supported": ["private_key_jwt"]}, "no way"),
])
def test_a_sign_in_server_that_does_not_fit_is_refused(
        remote, metadata, reason):
    remote.metadata = metadata
    with pytest.raises(McpAuthError, match=reason):
        mcp_oauth.discover(remote.url)


def test_a_server_on_https_cannot_name_an_http_address():
    with pytest.raises(McpAuthError, match="without HTTPS"):
        mcp_oauth._check_scheme("https://a.example/mcp", "http://a.example/x")


@pytest.mark.parametrize("way", ["client_secret_post", "client_secret_basic"])
def test_a_client_secret_goes_where_the_server_wants_it(way):
    client = {"client_id": "me", "client_secret": "s&1", "client_auth": way,
              "token_url": "https://a.example/token", "resource": "r",
              "refresh_token": "old"}
    answer = requests.Response()
    answer.status_code, answer._content = 200, b'{"access_token": "new"}'
    with patch("requests.request", return_value=answer) as sent:
        tokens = mcp_oauth.refresh(client)
    options = sent.call_args.kwargs
    assert options["allow_redirects"] is False
    if way == "client_secret_post":
        assert options["data"]["client_secret"] == "s&1"
    else:
        assert options["auth"] == ("me", "s%261")
        assert "client_secret" not in options["data"]
    # No new refresh token in the answer: the old one is still good.
    assert tokens["refresh_token"] == "old"


@pytest.mark.parametrize("agent, module", [
    (ClaudeCodeAgent, "subprocess.run"), (CodexAgent, "subprocess.Popen"),
    (GitHubCopilotAgent, "subprocess.run")])
def test_the_token_is_only_in_the_environment_of_the_agent(
        context, tower, agent, module):
    with patch(module, side_effect=RuntimeError("stop")) as start, \
            pytest.raises(RuntimeError, match="stop"):
        agent(Settings(), context.data_dir.parent).run("hi", "session")
    command = " ".join(start.call_args.args[0])
    assert tower.url in command and "CODEE_MCP_TOKEN_0" in command
    assert "access-1" not in command
    env = start.call_args.kwargs["env"]
    assert env["CODEE_MCP_TOKEN_0"] == "Bearer access-1"
    assert "PATH" in env


def test_opencode_gets_the_server_and_does_not_sign_in_itself(context, tower):
    root = context.data_dir.parent
    _save(context, tower.url, auth=store.HEADER, name="docs",
          header="X-Api-Key", value="right")
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "own": {"type": "http", "url": "https://own.example/mcp"}}}))
    config = json.loads(_environment(root)["OPENCODE_CONFIG_CONTENT"])
    assert config["mcp"] == {
        "tower": {"type": "remote", "url": tower.url, "enabled": True,
                  "headers": {"Authorization": "Bearer access-1"},
                  "oauth": False},
        "docs": {"type": "remote", "url": tower.url, "enabled": True,
                 "headers": {"X-Api-Key": "right"}, "oauth": False},
        # A server of the project keeps the sign-in of OpenCode.
        "own": {"type": "remote", "url": "https://own.example/mcp",
                "enabled": True}}
