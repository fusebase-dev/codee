import json
import os
import re
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from codee.lib.custom_mcp import mcp_config_json, run_servers_env
from codee_agent_abstract.provider import (
    AbstractCodingAgent, AgentModel, ContextUsage, PeepEntry)
from codee_agent_abstract.transcript import (
    clip, scan_jsonl, tail_jsonl, token_count, tool_summary)
from codee_agent_claude_code.credentials import config_dir
from codee_main_context.context import Settings
from codee_main_context.logging import get_logger


log = get_logger(__name__)

# The `claude` CLI has no command that enumerates its models, so this catalog is
# maintained by hand. It only feeds the admin UI's picker — the editor also takes
# a model id typed by hand, so a model missing here is still usable.
#
# The effort levels are the ones Claude Code's own model table grants each model
# (`--effort` and the skill `effort:` frontmatter take the same values): models
# before the 4.6 generation, and Haiku, have no effort control at all, the 4.6
# generation has no `xhigh`, and the defaults are what Claude Code falls back to.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORTS_WITHOUT_XHIGH = ("low", "medium", "high", "max")
MODELS = [
    AgentModel("claude-opus-5-6", "Claude Opus 5.6", EFFORTS, "medium"),
    AgentModel("claude-opus-5-5", "Claude Opus 5.5", EFFORTS, "medium"),
    AgentModel("claude-opus-5", "Claude Opus 5", EFFORTS, "high"),
    AgentModel("claude-sonnet-5-6", "Claude Sonnet 5.6", EFFORTS, "medium"),
    AgentModel("claude-sonnet-5", "Claude Sonnet 5", EFFORTS, "high"),
    AgentModel("claude-fable-5-2", "Claude Fable 5.2", EFFORTS, "high"),
    AgentModel("claude-fable-5-1", "Claude Fable 5.1", EFFORTS, "high"),
    AgentModel("claude-fable-5", "Claude Fable 5", EFFORTS, "high"),
    AgentModel("claude-opus-4-8", "Claude Opus 4.8", EFFORTS, "high"),
    AgentModel("claude-opus-4-7", "Claude Opus 4.7", EFFORTS, "xhigh"),
    AgentModel("claude-opus-4-6", "Claude Opus 4.6", EFFORTS_WITHOUT_XHIGH),
    AgentModel("claude-sonnet-4-6", "Claude Sonnet 4.6", EFFORTS_WITHOUT_XHIGH),
    AgentModel("claude-haiku-4-5", "Claude Haiku 4.5"),
    # The aliases follow the newest model of their tier, so they get that
    # model's levels but no default: it moves with the next release.
    AgentModel("opus", "Latest Opus (alias)", EFFORTS),
    AgentModel("sonnet", "Latest Sonnet (alias)", EFFORTS),
    AgentModel("haiku", "Latest Haiku (alias)"),
]

# What the CLI says when the account it is signed in as cannot be used at all:
# the token was refused, or it expired and the refresh token behind it is dead.
# It gives no exit code of its own for that, so the message is what tells an
# auth failure apart from every other way a run can fail.
_AUTH_FAILURE = re.compile(
    r"Failed to authenticate|OAuth (session|token) (has )?expired"
    r"|could not be refreshed|authentication_error|Please run /login"
    r"|Invalid API key", re.IGNORECASE)


class ClaudeAuthFailed(RuntimeError):
    """The CLI could not authenticate, so the run never reached the model."""


# Called once when a run fails to authenticate. It should leave the CLI signed
# in as something usable (the same account renewed, or the next one) and
# return whether it did, in which case the run is tried once more. Installed by
# whatever owns the accounts — the executor's key rotation — and absent in a
# process that has no business rewriting credentials.
AuthRecovery = Callable[[], bool]
_auth_recovery: AuthRecovery | None = None


def set_auth_recovery(recovery: AuthRecovery | None) -> None:
    global _auth_recovery
    _auth_recovery = recovery


# The transcript doesn't say how big the context window is, so it is looked up
# by model: 1M since the 4.6 generation, 200K before it and on Haiku 4.5.
WIDE_WINDOW = 1_000_000
NARROW_WINDOW = 200_000
_NARROW_WINDOW_MODEL = re.compile(
    r"^claude-(3|haiku-4|(opus|sonnet)-4(-[015])?(-\d{8})?$)")
# The CLI's own notices are saved as assistant turns of this "model", with
# usage all zero; they say nothing about the window.
SYNTHETIC_MODEL = "<synthetic>"
# What it writes there when a stopped session continues. Nobody said it.
NO_RESPONSE = "No response requested."
# Written to the transcript, as a system line, each time the session is
# compacted.
COMPACT_BOUNDARY = "compact_boundary"


class ClaudeCodeAgent(AbstractCodingAgent):
    """Runs the ``claude`` CLI in a fresh session, under the id the caller supplies."""

    DISPLAY_NAME = "Claude Code"
    CLI_COMMAND = "claude"
    MAX_BUDGET_USD = "20.00"
    TIMEOUT_SECONDS = 7200  # 2 hours
    # `--model` takes an alias for the latest model of a tier, so asking for the
    # best ones needs no version here and survives the next release.
    BEST_MODELS = ("opus", "sonnet", "haiku")
    MODEL_UNAVAILABLE = re.compile(
        r"issue with the selected model \(", re.IGNORECASE)
    TAKES_SYSTEM_NOTE = True

    def __init__(self, settings: Settings, cwd: Path):
        super().__init__(settings, cwd)

    @classmethod
    def list_models(cls) -> list[AgentModel]:
        return list(MODELS)

    @classmethod
    def default_model(cls, cwd: Path) -> str:
        if os.environ.get("ANTHROPIC_MODEL"):
            return ""  # It also wins when a session continues.
        # Not read: the managed settings of a company.
        for path in (cwd / ".claude" / "settings.local.json",
                     cwd / ".claude" / "settings.json",
                     config_dir() / "settings.json"):
            try:
                model = json.loads(path.read_text()).get("model")
            except (OSError, ValueError, AttributeError):
                continue
            if model:
                return str(model)
        return "default"  # The CLI's name for the default of the account.

    @classmethod
    def has_session(cls, session_id: str, cwd: Path) -> bool:
        path = _transcript(session_id, cwd)
        return path is not None and _has_user_message(path)

    @classmethod
    def peep(cls, session_id: str, cwd: Path,
             limit: int = 10) -> list[PeepEntry] | None:
        path = _transcript(session_id, cwd)
        if path is None:
            return []
        entries = [entry for record in tail_jsonl(path)
                   for entry in _entries(record)]
        return entries[-limit:]

    @classmethod
    def context_usage(cls, session_id: str,
                      cwd: Path) -> ContextUsage | None:
        path = _transcript(session_id, cwd)
        if path is None:
            return None
        tokens, model = 0, ""
        for record in tail_jsonl(path):
            message = record.get("message")
            if (record.get("type") != "assistant" or record.get("isSidechain")
                    or not isinstance(message, dict)
                    or message.get("model") == SYNTHETIC_MODEL
                    or not isinstance(message.get("usage"), dict)):
                continue
            usage = message["usage"]
            tokens = sum(token_count(usage.get(key)) for key in (
                "input_tokens", "cache_creation_input_tokens",
                "cache_read_input_tokens", "output_tokens"))
            model = str(message.get("model") or "")
        compactions = sum(
            1 for record in scan_jsonl(path, COMPACT_BOUNDARY.encode())
            if record.get("type") == "system"
            and record.get("subtype") == COMPACT_BOUNDARY)
        if not tokens and not compactions:
            return None
        return ContextUsage(tokens, _context_window(model, tokens) if tokens
                            else 0, compactions)

    @classmethod
    def run_cost(cls, session_id: str, cwd: Path, since: str) -> float | None:
        path = _transcript(session_id, cwd)
        if path is None:
            return None
        start = datetime.fromisoformat(since)
        # The calls of subagents are in their own files, next to the session.
        paths = [path, *(path.parent / session_id / "subagents").glob("*.jsonl")]
        # The CLI writes one record for each part of an answer, each with the
        # usage of the whole call, so a call is counted once by its id.
        costs: dict[str, float] = {}
        for record in (r for p in paths for r in scan_jsonl(p, b'"usage"')):
            message = record.get("message")
            if (record.get("type") != "assistant"
                    or not isinstance(message, dict)
                    or message.get("model") == SYNTHETIC_MODEL
                    or not isinstance(message.get("usage"), dict)):
                continue
            try:
                if datetime.fromisoformat(record["timestamp"]) < start:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            cost = message_cost(str(message.get("model") or ""),
                                message["usage"])
            if cost is None:
                return None
            costs[str(message.get("id") or len(costs))] = cost
        return sum(costs.values())

    def run(self, user_message: str, session_id: str, model: str = "",
            on_session_id: Callable[[str], None] | None = None,
            effort: str = "", context_tier: str = "",
            system_note: str = "") -> str:
        # The session is ours to name and the CLI is told to use it, so the
        # answer is known before the run starts.
        if on_session_id:
            on_session_id(session_id)
        return self._run(user_message, session_id, model, effort, False,
                         system_note)

    def continue_conversation(
        self,
        user_message: str,
        session_id: str,
        model: str = "",
        on_session_id: Callable[[str], None] | None = None,
        effort: str = "",
        context_tier: str = "",
        system_note: str = "",
    ) -> str:
        if on_session_id:
            on_session_id(session_id)
        return self._run(user_message, session_id, model, effort, True,
                         system_note)

    def _run(self, user_message: str, session_id: str, model: str,
             effort: str, resume: bool, system_note: str) -> str:
        try:
            return self._run_once(user_message, session_id, model, effort,
                                  resume, system_note)
        except ClaudeAuthFailed as error:
            log.warning("Claude Code could not authenticate for session %s: %s",
                        session_id, error)
            recovery = _auth_recovery
            if recovery is None:
                raise
            try:
                recovered = recovery()
            except Exception as recovery_error:  # noqa: BLE001 - the run's error is the one to report
                log.error("Recovering from the auth failure failed: %s",
                          recovery_error, exc_info=True)
                raise error from None
            if not recovered:
                log.warning("No usable Claude account to retry session %s on.",
                            session_id)
                raise
        # The failed attempt may already have written the session (the prompt,
        # then the CLI's own error turn), and a second --session-id for it
        # would be refused as taken — so it is resumed when it is there.
        retry_resume = resume or _transcript(session_id, self._cwd) is not None
        log.info("Retrying session %s after the auth failure.", session_id)
        return self._run_once(user_message, session_id, model, effort,
                              retry_resume, system_note)

    def _run_once(self, user_message: str, session_id: str, model: str,
                  effort: str, resume: bool, system_note: str) -> str:
        cmd = [
            self.CLI_COMMAND,
            "-p", user_message,
            "--resume" if resume else "--session-id", session_id,
            "--max-budget-usd", self.MAX_BUDGET_USD,
            "--output-format", "json",
            "--permission-mode", "bypassPermissions",
        ]
        # Skill triggers pass no model: Claude Code reads the skill's `model:`
        # frontmatter itself, and a flag here would override it. Only a caller
        # with no frontmatter to read (workflow inference) names one explicitly.
        if model:
            cmd += ["--model", model]
        # The same holds for the skill's `effort:` frontmatter.
        if effort:
            cmd += ["--effort", effort]
        # Not in the message: all text after a slash command is its argument.
        if system_note:
            cmd += ["--append-system-prompt", system_note]
        # Next to the project's `.mcp.json`, which Claude Code reads itself.
        servers, server_env = run_servers_env(self._cwd)
        if servers:
            cmd += ["--mcp-config", json.dumps(mcp_config_json(servers))]

        log.info("Running claude with message: %s", user_message)
        log.debug("cwd=%s cmd=%s", self._cwd, " ".join(cmd))

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.TIMEOUT_SECONDS,
                cwd=self._cwd,
                env={**os.environ, **server_env},
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Claude CLI timed out after 2 hours")

        stdout = result.stdout or ""
        stderr = result.stderr or ""
        log.debug("claude exited %d (%d bytes stdout, %d bytes stderr)",
                  result.returncode, len(stdout), len(stderr))

        try:
            response = json.loads(stdout)
        except json.JSONDecodeError:
            response = None
        if not isinstance(response, dict):
            response = None
        # The reason a run failed is in the JSON result, even when the CLI
        # also exits non-zero; stderr then usually holds only incidental
        # warnings, so it is the fallback rather than the message.
        reason = str(response.get("result") or "") if response else ""

        # Only a failed run is read for an auth failure: a successful one's
        # answer may well talk about expired OAuth tokens.
        failed = result.returncode != 0 or bool(
            response and response.get("is_error"))
        if failed and (_AUTH_FAILURE.search(reason)
                       or _AUTH_FAILURE.search(stderr)
                       or (response is None and _AUTH_FAILURE.search(stdout))):
            raise ClaudeAuthFailed(
                f"Claude CLI could not authenticate: "
                f"{(reason or stderr).strip()[:500]}")

        # Raise on any non-success so callers retry. Over-limit exits non-zero;
        # a completed-but-errored run sets is_error in the JSON.
        if result.returncode != 0:
            raise RuntimeError(
                f"Claude CLI exited {result.returncode}: "
                f"{(reason or stderr).strip()[:500]}"
            )

        if response is None:
            return stdout
        if response.get("is_error"):
            raise RuntimeError(
                f"Claude run errored ({response.get('subtype', 'unknown')}): "
                f"{reason[:500]}"
            )
        return response.get("result", stdout)


# API prices in USD per million tokens: input, output, cache read. A cache
# write costs 1.25 times the input for 5 minutes and 2 times for 1 hour.
# A model id matches the longest key it starts with, so a dated id such as
# claude-haiku-4-5-20251001 finds its family. Checked 22 Dec 2026.
# ponytail: Haiku 5.5 prompts over 100K cost more ($0.50 / $2.50); not counted.
PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-mythos-5-2": (8.0, 40.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-mythos-5": (10.0, 50.0, 1.0),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-opus-4-5": (5.0, 25.0, 0.50),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-sonnet-4-5": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
# Fast mode costs two times the standard price.
FAST_FACTOR = 2


def message_cost(model: str, usage: dict) -> float | None:
    """The price in USD of one API call, None for a model with no price."""
    keys = [key for key in PRICES if model.startswith(key)]
    if not keys:
        return None
    input_price, output_price, read_price = PRICES[max(keys, key=len)]
    written = usage.get("cache_creation")
    if isinstance(written, dict):
        hour = token_count(written.get("ephemeral_1h_input_tokens"))
        minutes = token_count(written.get("ephemeral_5m_input_tokens"))
    else:
        hour, minutes = 0, token_count(usage.get("cache_creation_input_tokens"))
    cost = (token_count(usage.get("input_tokens")) * input_price
            + token_count(usage.get("output_tokens")) * output_price
            + token_count(usage.get("cache_read_input_tokens")) * read_price
            + minutes * input_price * 1.25 + hour * input_price * 2)
    if usage.get("speed") == "fast":
        cost *= FAST_FACTOR
    return cost / 1_000_000


# A session id names a file, so anything that could step out of the projects
# directory is refused rather than looked up.
_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _transcript(session_id: str, cwd: Path) -> Path | None:
    """Where the CLI is writing ``session_id``, or None before it starts.

    The CLI files a session under its cwd with every character that is not a
    letter or a digit turned into a dash. A long cwd is shortened and hashed
    instead, and a symlinked one may be resolved first, so when the expected
    folder has no such file every project folder is tried.
    """
    if not _SESSION_ID.match(session_id or ""):
        return None
    projects = config_dir() / "projects"
    name = f"{session_id}.jsonl"
    expected = projects / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / name
    if expected.is_file():
        return expected
    # Not one glob for "*/name": with hundreds of folders it takes 4 times as
    # long, and an open chat page asks each second.
    paths = (folder / name for folder in projects.glob("*"))
    return next((path for path in paths if path.is_file()), None)


# Quotes inside a message are escaped, so only a record's own type matches.
_USER_RECORD = re.compile(rb'"type":\s*"user"')


def _has_user_message(path: Path) -> bool:
    """Whether the transcript holds a message yet.

    The CLI writes a few records of its own first, and refuses to resume a
    session that has only those.
    """
    try:
        with path.open("rb") as transcript:
            return any(_USER_RECORD.search(line) for line in transcript)
    except OSError:
        return False


def _context_window(model: str, tokens: int) -> int:
    """The context window ``model`` runs with, given ``tokens`` already in it.

    A session holding more than the narrow window must have the wide one,
    whatever its model looks like.
    """
    if _NARROW_WINDOW_MODEL.match(model) and tokens <= NARROW_WINDOW:
        return NARROW_WINDOW
    return WIDE_WINDOW


def _entries(record: dict) -> list[PeepEntry]:
    """The steps one transcript line carries: what the model thought, said or ran.

    Only the model's own turns are read. The CLI saves most thinking blocks
    without their text, and those are skipped rather than shown empty.
    """
    if record.get("type") != "assistant":
        return []
    message = record.get("message") or {}
    content = message.get("content")
    if not isinstance(content, list):
        return []
    timestamp = str(record.get("timestamp") or "")
    entries = []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking" and str(block.get("thinking") or "").strip():
            entries.append(PeepEntry("thinking", clip(block["thinking"]),
                                     timestamp))
        elif (message.get("model") == SYNTHETIC_MODEL
              and block.get("text") == NO_RESPONSE):
            continue
        elif kind == "text" and str(block.get("text") or "").strip():
            entries.append(PeepEntry("text", clip(block["text"]), timestamp))
        elif kind == "tool_use":
            entries.append(PeepEntry(
                "tool", tool_summary(str(block.get("name") or "tool"),
                                     block.get("input")), timestamp))
    return entries
