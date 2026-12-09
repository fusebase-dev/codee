"""Connect Codee's coding agents to the FuseBase knowledge-base MCP."""
import json
from pathlib import Path

import requests

from codee_plugin_abstract.plugin import (
    AbstractCodeePlugin, HttpMcpServer, PluginAction, PluginField)

DEFAULT_URL = "https://knowledge-base.dev-thefusebase.com/mcp"
SERVER_NAME = "knowledge"
TIMEOUT_SECONDS = 20


class KnowledgePlugin(AbstractCodeePlugin):
    NAME = "knowledge"
    DISPLAY_NAME = "Knowledge base"
    # Off until a token is saved: an empty server entry would fail every run.
    ENABLED_BY_DEFAULT = False
    SETTINGS_FIELDS = [
        PluginField(
            "url", "MCP URL",
            hint="The knowledge base MCP endpoint.",
            placeholder=DEFAULT_URL,
            default=DEFAULT_URL),
        PluginField(
            "token", "Bearer token",
            hint="The site password. The knowledge base has no "
                 "client-credentials grant, so a headless agent sends this.",
            secret=True),
    ]
    ACTIONS = [PluginAction("test", "Test connection")]
    DESCRIPTION = """\
Distilled FuseBase team knowledge: short reviewed rules (atoms) and procedures
(skills). While this plugin is on and a token is saved, Codee writes an HTTP
MCP server named `knowledge` into `.mcp.json`. The skill **knowledge-base**
tells the agent to search it before investigating from scratch.

The token is the site password. It is stored in Codee's settings like other
plugin secrets and sent as a bearer header.
"""

    def mcp_servers(self, settings):
        token = (settings.get("token") or "").strip()
        url = (settings.get("url") or DEFAULT_URL).strip()
        if not token or not url:
            return []
        return [HttpMcpServer(
            name=SERVER_NAME,
            url=url,
            headers={"Authorization": f"Bearer {token}"},
        )]

    def skills_dir(self):
        return Path(__file__).parent / "skills"

    def run_action(self, key, settings):
        if key != "test":
            return super().run_action(key, settings)
        token = (settings.get("token") or "").strip()
        url = (settings.get("url") or DEFAULT_URL).strip()
        if not token:
            raise RuntimeError("Save a bearer token first.")
        if not url:
            raise RuntimeError("Save the MCP URL first.")
        return probe(url, token)


def probe(url: str, token: str) -> str:
    """One MCP initialize call. Returns a short line, or raises with the reason."""
    response = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "fuserun-knowledge", "version": "0.1.0"},
            },
        },
        timeout=TIMEOUT_SECONDS,
    )
    if response.status_code in (401, 403):
        raise RuntimeError("The knowledge base refused the token.")
    if response.status_code >= 400:
        raise RuntimeError(
            f"The knowledge base answered HTTP {response.status_code}.")
    payload = _rpc_payload(response)
    result = payload.get("result") if isinstance(payload, dict) else None
    info = result.get("serverInfo") if isinstance(result, dict) else None
    name = info.get("name") if isinstance(info, dict) else ""
    if name:
        return f"Connected to {name}."
    if isinstance(result, dict):
        return "Connected."
    raise RuntimeError("The knowledge base did not accept the MCP handshake.")


def _rpc_payload(response: requests.Response) -> dict:
    text = response.text.strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        raw = line[len("data:"):].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}
