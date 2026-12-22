"""The sign-in to remote MCP servers and what an agent run gets, against a real
MCP server with a small OAuth server in the same process."""
import base64
import hashlib
import json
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

    def tokens(self) -> JSONResponse:
        self.issued += 1
        access = f"access-{self.issued}"
        self.valid.add(f"Bearer {access}")
        self.refresh_token = f"refresh-{self.issued}"
        return JSONResponse({
            "access_token": access, "token_type": "Bearer",
            "refresh_token": self.refresh_token, "expires_in": 3600})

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
                return JSONResponse({"error": "invalid_grant"},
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
    _age(context, tower.id, 60)
    assert _runs(context)["tower"]["headers"]["Authorization"] \
        == "Bearer access-1"
    _age(context, tower.id, -1)
    assert _runs(context) == {}
    assert not store.get(context, tower.id).needs_sign_in
    remote.token_status = 0
    assert "tower" in _runs(context)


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

    with patch.object(mcp_oauth, "refresh", refresh):
        custom_mcp.auth_headers(context, server)
    assert store.servers(context) == []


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


def test_opencode_gets_the_server_in_its_config(context, tower):
    config = json.loads(
        _environment(context.data_dir.parent)["OPENCODE_CONFIG_CONTENT"])
    assert config["mcp"] == {"tower": {
        "type": "remote", "url": tower.url, "enabled": True,
        "headers": {"Authorization": "Bearer access-1"}}}
