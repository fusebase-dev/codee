"""Putting MCP servers into the project's ``.mcp.json``.

Coding agents disagree about how that file is shaped. Claude Code reads its
servers out of ``mcpServers`` and infers a stdio transport from the presence of
``command``; GitHub Copilot reads ``servers`` and wants the transport spelled
out. Neither minds the other's key, so one file carrying both sections is
readable by both agents and the project keeps a single place to look.

Codex reads neither: its servers live in ``[mcp_servers]`` in its own
``config.toml``, and the project file reaches it only when something lifts the
servers out and hands them over per run. :func:`read_mcp_servers` is that way
back out, so the file stays the one place a server is configured.

This translation lives here rather than in the tasks providers on purpose: a
provider knows which server speaks to its backend, and nothing about which agent
will be told to run it.
"""
import json
import os
from pathlib import Path

from codee_tasks_abstract.provider import McpServer


MCP_FILE = ".mcp.json"

# Top-level section each agent reads its servers from.
CLAUDE_CODE_KEY = "mcpServers"
COPILOT_KEY = "servers"


def mcp_file(root: Path) -> Path:
    return Path(root) / MCP_FILE


def _claude_code_entry(server: McpServer) -> dict:
    entry = {"command": server.command, "args": list(server.args)}
    # Omitted rather than written empty: a server that authenticates some other
    # way (an Azure CLI login, say) has no environment to carry, and an empty
    # `env` in the file reads like one that was meant to be filled in.
    if server.env:
        entry["env"] = dict(server.env)
    return entry


def _copilot_entry(server: McpServer) -> dict:
    # Copilot has no default transport: a server without a type is skipped.
    return {"type": "stdio", **_claude_code_entry(server)}


def _load(path: Path) -> dict:
    """Read the existing config, or start an empty one.

    A file that isn't a JSON object is refused rather than replaced: it was
    written by hand or by another tool, and overwriting it would lose servers
    this project may depend on. The settings page shows the message as-is.
    """
    if not path.exists():
        return {}
    try:
        config = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc}); "
                         "fix or remove it and try again.") from exc
    if not isinstance(config, dict):
        raise ValueError(f"{path} does not hold a JSON object; "
                         "fix or remove it and try again.")
    return config


def _section(config: dict, key: str, path: Path) -> dict:
    section = config.get(key)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError(f'"{key}" in {path} is not a JSON object; '
                         "fix or remove it and try again.")
    return section


def find_mcp_server(root: Path, name: str) -> dict | None:
    """The server configured under ``name``, or None if there isn't one.

    Only the Claude Code section is consulted: the two are written together, so
    one answers for both. A file that can't be read counts as "not configured"
    rather than raising — this answers a yes/no question the settings page asks
    on every load, and the setup that would fix such a file reports it properly.
    """
    path = mcp_file(root)
    try:
        entry = _section(_load(path), CLAUDE_CODE_KEY, path).get(name)
    except (OSError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


def _stdio_server(entry: dict) -> dict:
    args = entry.get("args")
    env = entry.get("env")
    return {
        "command": str(entry["command"]),
        "args": [str(arg) for arg in args] if isinstance(args, list) else [],
        "env": ({str(key): str(value) for key, value in env.items()}
                if isinstance(env, dict) else {}),
    }


def _http_server(entry: dict) -> dict:
    headers = entry.get("headers")
    return {
        "url": str(entry["url"]),
        "headers": ({str(key): str(value) for key, value in headers.items()}
                    if isinstance(headers, dict) else {}),
    }


def read_mcp_servers(root: Path) -> dict[str, dict]:
    """Every server the project has configured, keyed by name.

    A stdio server is ``command``/``args``/``env``. An HTTP server is
    ``url``/``headers``. An agent that wants another shape translates from
    there. Only the Claude Code section is read, for the same reason
    :func:`find_mcp_server` reads it: the two are written together.

    A missing or broken file counts as "nothing configured" rather than raising.
    This is asked on the way into an agent run, where no server at all is a
    normal answer and a file that needs fixing is reported by the settings page.
    """
    path = mcp_file(root)
    try:
        section = _section(_load(path), CLAUDE_CODE_KEY, path)
    except (OSError, ValueError):
        return {}

    servers = {}
    for name, entry in section.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("command"):
            servers[str(name)] = _stdio_server(entry)
        elif entry.get("url"):
            servers[str(name)] = _http_server(entry)
    return servers


def write_mcp_server(root: Path, server: McpServer) -> Path:
    """Add or update ``server`` in the project's ``.mcp.json``.

    Only the entry under ``server.name`` is touched, in both agents' sections;
    every other server and every other key in the file survives, so this can be
    run again after the credentials change.
    """
    path = mcp_file(root)
    config = _load(path)
    for key, entry in ((CLAUDE_CODE_KEY, _claude_code_entry(server)),
                       (COPILOT_KEY, _copilot_entry(server))):
        section = _section(config, key, path)
        section[server.name] = entry
        config[key] = section

    _store(path, config)
    return path


def _http_entry(url: str, headers: dict[str, str]) -> dict:
    entry = {"type": "http", "url": url}
    if headers:
        entry["headers"] = dict(headers)
    return entry


def sync_http_mcp_servers(
    root: Path,
    servers: dict[str, tuple[str, dict[str, str]]],
    managed: set[str],
) -> set[str]:
    """Write the HTTP servers Codee owns and drop the ones it no longer does.

    ``servers`` is name -> (url, headers). ``managed`` is the names a previous
    sync wrote. Only those names are removed; a server somebody else put in
    the file stays. Returns the names now managed.

    A missing file with nothing to write is left missing.
    """
    path = mcp_file(root)
    if not servers and not managed and not path.exists():
        return set()
    config = _load(path)
    wanted = set(servers)
    for key in (CLAUDE_CODE_KEY, COPILOT_KEY):
        section = _section(config, key, path)
        for name in managed - wanted:
            section.pop(name, None)
        for name, (url, headers) in servers.items():
            section[name] = _http_entry(url, headers)
        config[key] = section
    _store(path, config)
    return wanted


def _store(path: Path, config: dict) -> None:
    """Replace ``path`` with ``config`` when the bytes would change.

    The executor and the admin UI both rewrite this file. Skipping an identical
    write means a tick does not race a save that changed nothing. The temporary
    name includes the process id, so the two processes never share one temp file.
    """
    text = json.dumps(config, indent=2) + "\n"
    try:
        current = path.read_text()
    except OSError:
        current = None
    if current == text:
        return
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(text)
    os.replace(temp, path)
