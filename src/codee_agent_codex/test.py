import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codee_agent_codex.provider import (
    CodexAgent, _await_result, _mcp_overrides, _toml)
from codee_main_context.context import Settings

SESSION = "82232f47-df60-4cb3-8c3a-de12074c9205"
# Codex mints this itself and announces it; nothing here hands it one.
THREAD = "01a0997b-f37e-70e1-9c5d-f61c6de133b9"


def _event(kind: str, **fields) -> str:
    return json.dumps({"type": kind, **fields})


def _item(kind: str, **fields) -> str:
    return _event("item.completed", item={"id": "item_0", "type": kind, **fields})


def _stream(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def _turn(*lines: str, message: str = "Done, PR is up.") -> str:
    """A whole successful run: thread, turn, a reply, and a clean finish."""
    return _stream(_event("thread.started", thread_id=THREAD),
                   _event("turn.started"),
                   *lines,
                   _item("agent_message", text=message),
                   _event("turn.completed", usage={}))


class _FakeProcess:
    """A `codex exec` whose pipes hand back canned lines, as Popen would.

    The provider streams both pipes on their own threads and waits, so the fake
    has to behave like real file objects (iterable, closeable) rather than mocks.
    """

    def __init__(self, stdout: str, stderr: str, returncode: int, timeout: bool):
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO(stderr)
        self.returncode = returncode
        self._timeout = timeout
        self.killed = False

    def wait(self, timeout=None):
        if self._timeout:
            raise subprocess.TimeoutExpired("codex", timeout or 0)
        return self.returncode

    def kill(self):
        self.killed = True
        self._timeout = False


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0,
               timeout: bool = False):
    return _FakeProcess(stdout, stderr, returncode, timeout)


class CodexRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path("/repo")
        self.agent = CodexAgent(Settings(), self.root)

    def _run(self, completed, model: str = "", message: str = "/do-it CORE-1",
             effort: str = "") -> str:
        self.reported = []
        with patch("subprocess.Popen", return_value=completed) as popen:
            self.captured = popen
            return self.agent.run(message, SESSION, model, self.reported.append,
                                  effort)

    def test_shared_memory_only_seeds_new_threads(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            memory = Path(root) / "memory"
            memory.mkdir()
            (memory / "MEMORY.md").write_text(
                "- [Café](cafe.md) — summary\n" + "x" * 17000 + "too late",
                encoding="utf-8")
            (memory / "cafe.md").write_text("private note", encoding="utf-8")
            agent = CodexAgent(Settings(), Path(root))

            def start(cmd, **kwargs):
                self.assertEqual(cmd[-2:], ["--", "-"])
                self.assertNotIn("cafe.md", " ".join(cmd))
                prompt = kwargs["stdin"].read()
                self.assertIn("[Café](cafe.md)", prompt)
                self.assertNotIn("too late", prompt)
                self.assertNotIn("private note", prompt)
                self.assertTrue(prompt.endswith("User request:\nReview this"))
                return _completed(_turn())

            with patch("subprocess.Popen", side_effect=start):
                agent.run("Review this", SESSION)
            with patch("subprocess.Popen", return_value=_completed(_turn())) as popen:
                agent.continue_conversation("Continue", THREAD)
            self.assertEqual(popen.call_args.args[0][-2:], [THREAD, "Continue"])
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_empty_memory_directory_can_receive_its_first_note(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "memory").mkdir()

            def start(cmd, **kwargs):
                prompt = kwargs["stdin"].read()
                self.assertIn("memory/MEMORY.md", prompt)
                self.assertIn("metadata.type", prompt)
                self.assertTrue(prompt.endswith("Remember this"))
                return _completed(_turn())

            with patch("subprocess.Popen", side_effect=start):
                CodexAgent(Settings(), Path(root)).run("Remember this", SESSION)

    def test_the_skill_effort_is_a_config_override(self) -> None:
        # `codex exec` has no effort flag, only the config key.
        self._run(_completed(_turn()), "gpt-6-astra", effort="xhigh")

        cmd = self._cmd()
        self.assertEqual(cmd[cmd.index("-c") + 1],
                         'model_reasoning_effort="xhigh"')
        self.assertLess(cmd.index("-c"), cmd.index("--"))

    def test_no_effort_adds_no_override(self) -> None:
        self._run(_completed(_turn()), "gpt-6-astra")

        self.assertFalse(any(arg.startswith("model_reasoning_effort")
                             for arg in self._cmd()))

    def test_continuing_keeps_the_effort(self) -> None:
        with patch("subprocess.Popen", return_value=_completed(_turn())) as popen:
            self.agent.continue_conversation("And now?", THREAD, effort="low")

        self.assertIn('model_reasoning_effort="low"', popen.call_args.args[0])

    def _cmd(self) -> list[str]:
        return self.captured.call_args.args[0]

    def test_returns_the_last_agent_message(self) -> None:
        stdout = _turn(_item("agent_message", text="Looking at it"),
                       _item("command_execution", command="ls"),
                       message="Done, PR is up.\n")

        self.assertEqual(self._run(_completed(stdout)), "Done, PR is up.")

    def test_runs_headless_with_every_permission_granted(self) -> None:
        self._run(_completed(_turn()))

        cmd = self._cmd()
        self.assertEqual(cmd[:2], ["codex", "exec"])
        for flag in ("--json", "--skip-git-repo-check",
                     "--dangerously-bypass-approvals-and-sandbox"):
            self.assertIn(flag, cmd)
        self.assertEqual(self.captured.call_args.kwargs["cwd"], self.root)
        self.assertEqual(self.captured.call_args.kwargs["stdin"],
                         subprocess.DEVNULL)

    def test_the_session_id_is_not_passed_on(self) -> None:
        # Codex has no flag to be handed one; it names its own thread instead.
        self._run(_completed(_turn()))

        self.assertNotIn(SESSION, self._cmd())
        self.assertNotIn("resume", self._cmd())

    def test_continuing_resumes_the_thread(self) -> None:
        with patch("subprocess.Popen", return_value=_completed(_turn())) as popen:
            response = self.agent.continue_conversation("And now?", THREAD)

        self.assertEqual(response, "Done, PR is up.")
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[:3], ["codex", "exec", "resume"])
        self.assertEqual(cmd[-3:], ["--", THREAD, "And now?"])

    def test_the_thread_codex_opened_is_reported_back(self) -> None:
        # What the dashboard links its session viewer to while the run is live.
        self._run(_completed(_turn()))

        self.assertEqual(self.reported, [THREAD])

    def test_a_run_that_never_opened_a_thread_reports_nothing(self) -> None:
        with self.assertRaises(RuntimeError):
            self._run(_completed(stderr="not logged in", returncode=1))

        self.assertEqual(self.reported, [])

    def test_the_prompt_is_fenced_off_from_the_subcommands(self) -> None:
        # `codex exec review` is a subcommand, so a skill called `/review` would
        # never reach the model without the separator.
        self._run(_completed(_turn()), message="/review CORE-1")

        cmd = self._cmd()
        self.assertEqual(cmd[-2:], ["--", "/review CORE-1"])

    def test_the_skill_model_is_passed_on_the_command_line(self) -> None:
        self._run(_completed(_turn()), model="gpt-6-astra")

        cmd = self._cmd()
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6-astra")

    def test_long_context_on_new_and_resumed_runs(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(
                os.environ, {"CODEX_HOME": home}):
            Path(home, "models_cache.json").write_text(json.dumps({"models": [
                {"slug": "large", "context_window": 272000,
                 "max_context_window": 872000},
                {"slug": "small", "context_window": 128000,
                 "max_context_window": 256000}]}))
            self._run(_completed(_turn()), model="large")
            cmd = self._cmd()
            self.assertIn("model_context_window=872000", cmd[:cmd.index("--")])
            self.assertIn("model_auto_compact_token_limit=800000", cmd)
            with patch("subprocess.Popen", return_value=_completed(_turn())) as proc:
                self.agent.continue_conversation("Next", THREAD, "small",
                                                 context_tier="long_context")
            cmd = proc.call_args.args[0]
            self.assertIn("model_context_window=256000", cmd)
            self.assertFalse(any(a.startswith("model_auto_compact") for a in cmd))
            with patch("subprocess.Popen", return_value=_completed(_turn())) as proc:
                self.agent.run("Do it", SESSION, "large", context_tier="standard_context")
            self.assertFalse(any(a.startswith("model_context_window")
                                 for a in proc.call_args.args[0]))

    def test_unverified_limits_leave_cli_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as home, patch.dict(
                os.environ, {"CODEX_HOME": home}):
            for raw in (None, "{", '{"models":null}', '{"models":[null]}',
                        '{"models":[{"slug":"test","context_window":100}]}',
                        '{"models":[{"slug":"test","context_window":100,'
                        '"max_context_window":100}]}',
                        '{"models":[{"slug":"test-v2","context_window":100,'
                        '"max_context_window":200}]}'):
                with self.subTest(raw=raw):
                    if raw is not None:
                        Path(home, "models_cache.json").write_text(raw)
                    self._run(_completed(_turn()), model="test")
                    self.assertFalse(any(a.startswith(("model_context_window",
                                                       "model_auto_compact"))
                                         for a in self._cmd()))

    def test_no_model_leaves_the_agent_on_its_default(self) -> None:
        self._run(_completed(_turn()))

        self.assertNotIn("--model", self._cmd())

    def test_the_best_model_is_a_codex_catalog_id(self) -> None:
        # Codex has no latest-tier alias, so this id is pinned by hand and only
        # a real catalog id will be accepted by the CLI.
        self.assertEqual(CodexAgent.best_model(), "gpt-6-astra")
        self.assertGreaterEqual(len(CodexAgent.best_models()), 3)

    def test_only_an_unavailable_model_is_reported_as_one(self) -> None:
        for message, expected in (
            ("Codex CLI exited 1: The 'nope' model is not supported.", True),
            ("Codex CLI exited 1: The model `nope` does not exist or you do "
             "not have access to it.", True),
            ("Codex CLI exited 1: usage limit reached", False),
        ):
            with self.subTest(message):
                self.assertIs(CodexAgent.is_model_unavailable(
                    RuntimeError(message)), expected)

    def test_a_non_zero_exit_raises_with_the_reason_from_the_stream(self) -> None:
        # Codex reports why it failed in the JSONL, leaving stderr empty.
        stdout = _stream(
            _event("thread.started", thread_id=THREAD),
            _event("error", message="The 'nope' model is not supported."))

        with self.assertRaises(RuntimeError) as raised:
            self._run(_completed(stdout, returncode=1))

        self.assertIn("not supported", str(raised.exception))

    def test_a_turn_that_fails_midway_raises(self) -> None:
        # The CLI can still exit 0 after a failed turn, so the absence of
        # turn.completed is what says the run did not finish.
        stdout = _stream(
            _event("thread.started", thread_id=THREAD),
            _event("turn.started"),
            _item("agent_message", text="Half way there"),
            _event("turn.failed", error={"message": "stream disconnected"}))

        with self.assertRaises(RuntimeError) as raised:
            self._run(_completed(stdout))

        self.assertIn("stream disconnected", str(raised.exception))

    def test_a_turn_that_says_nothing_raises(self) -> None:
        stdout = _stream(_event("thread.started", thread_id=THREAD),
                         _event("turn.started"),
                         _event("turn.completed", usage={}))

        with self.assertRaises(RuntimeError):
            self._run(_completed(stdout))

    def test_output_that_is_not_the_event_stream_is_handed_back(self) -> None:
        # A CLI that called itself successful is not failed on our account.
        self.assertEqual(self._run(_completed("plain text\n")), "plain text\n")

    def test_a_timeout_kills_the_process_and_raises(self) -> None:
        # Left alive it would hold a worker slot for the rest of the process.
        process = _completed(timeout=True)

        with patch("subprocess.Popen", return_value=process):
            with self.assertRaises(RuntimeError):
                self.agent.run("/do-it CORE-1", SESSION)

        self.assertTrue(process.killed)


class CodexMcpTest(unittest.TestCase):
    """Codex reads `[mcp_servers]` from its own config, never the project file."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())

    def _write(self, config: dict) -> None:
        (self.root / ".mcp.json").write_text(json.dumps(config))

    def test_each_project_server_becomes_a_config_override(self) -> None:
        self._write({"mcpServers": {"ado": {
            "command": "npx", "args": ["-y", "@azure/mcp"],
            "env": {"ADO_PAT": "secret"}}}})

        self.assertEqual(_mcp_overrides(self.root), [
            "-c",
            'mcp_servers.ado={"command" = "npx", "args" = ["-y", "@azure/mcp"], '
            '"env" = {"ADO_PAT" = "secret"}}',
        ])

    def test_a_server_with_no_environment_carries_none(self) -> None:
        self._write({"mcpServers": {"ado": {"command": "npx", "args": []}}})

        self.assertEqual(_mcp_overrides(self.root),
                         ["-c", 'mcp_servers.ado={"command" = "npx", "args" = []}'])

    def test_a_project_without_the_file_passes_no_overrides(self) -> None:
        self.assertEqual(_mcp_overrides(self.root), [])

    def test_a_broken_file_passes_no_overrides_rather_than_failing_the_run(self) -> None:
        (self.root / ".mcp.json").write_text("{not json")

        self.assertEqual(_mcp_overrides(self.root), [])

    def test_quotes_and_backslashes_in_a_value_survive(self) -> None:
        # The override is parsed as TOML, so a Windows path or a quoted argument
        # has to come out escaped rather than ending the string early.
        self.assertEqual(_toml({"a": 'say "hi"\\now'}),
                         '{"a" = "say \\"hi\\"\\\\now"}')


class CodexModelsTest(unittest.TestCase):
    def test_the_catalog_comes_back_as_ids_and_display_names(self) -> None:
        result = {"data": [{"id": "gpt-6-astra", "displayName": "GPT-6-Astra"},
                           {"id": "gpt-5.5", "displayName": "GPT-5.5"}]}

        with patch("codee_agent_codex.provider._context_windows",
                   return_value={"gpt-6-astra": (272000, 872000)}), \
                patch("codee_agent_codex.provider.subprocess.Popen"), \
                patch("codee_agent_codex.provider._send"), \
                patch("codee_agent_codex.provider._await_result",
                      return_value=result):
            models = CodexAgent.list_models()

        self.assertEqual(models[0].context_tiers,
                         (("long_context", "872K"), ("standard_context", "272K")))
        self.assertEqual(models[1].context_tiers, ())
        self.assertEqual([(model.id, model.name) for model in models],
                         [("gpt-6-astra", "GPT-6-Astra"), ("gpt-5.5", "GPT-5.5")])

    def test_each_model_carries_its_effort_levels_and_default(self) -> None:
        result = {"data": [
            {"id": "gpt-6-astra", "displayName": "GPT-6-Astra",
             "supportedReasoningEfforts": [
                 {"reasoningEffort": "low", "description": "Fast"},
                 {"reasoningEffort": "ultra", "description": "Delegates"}],
             "defaultReasoningEffort": "low"},
            # A default the model doesn't list is not offered as one.
            {"id": "gpt-5.5", "supportedReasoningEfforts": ["high"],
             "defaultReasoningEffort": "medium"},
            {"id": "gpt-legacy"},
        ]}

        with patch("codee_agent_codex.provider.subprocess.Popen"), \
                patch("codee_agent_codex.provider._send"), \
                patch("codee_agent_codex.provider._await_result",
                      return_value=result):
            models = CodexAgent.list_models()

        self.assertEqual([(m.efforts, m.default_effort) for m in models],
                         [(("low", "ultra"), "low"), (("high",), ""), ((), "")])

    def test_a_cli_that_cannot_be_asked_yields_an_empty_list(self) -> None:
        # The skill editor falls back to a hand-typed id, so a missing or
        # signed-out CLI must not break the page.
        with patch("codee_agent_codex.provider.subprocess.Popen",
                   side_effect=FileNotFoundError("codex")):
            self.assertEqual(CodexAgent.list_models(), [])

    def test_an_app_server_that_exits_is_reported_rather_than_waited_out(self) -> None:
        process = Mock()
        process.poll.return_value = 1
        process.returncode = 1
        process.stderr.read.return_value = "not logged in"

        with self.assertRaises(RuntimeError) as raised:
            _await_result(process, _EmptyQueue(), 2)

        self.assertIn("not logged in", str(raised.exception))


class _EmptyQueue:
    """A queue that never has a line, so the exit check is what answers."""

    def get(self, timeout: float = 0):
        raise __import__("queue").Empty


if __name__ == "__main__":
    unittest.main()


class CodexPeepTest(unittest.TestCase):
    THREAD = "01a03949-7aee-70e0-af79-2b81ba610169"

    def _item(self, payload: dict, timestamp: str = "") -> dict:
        return {"timestamp": timestamp, "type": "response_item",
                "payload": payload}

    def test_reads_the_last_steps_from_the_threads_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            day = Path(temporary_directory) / "sessions" / "2026" / "10" / "01"
            day.mkdir(parents=True)
            lines = [
                {"type": "session_meta", "payload": {"id": self.THREAD}},
                self._item({"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "/nightly"}]}),
                self._item({"type": "reasoning", "summary": [],
                            "encrypted_content": "gAAA"}),
                self._item({"type": "reasoning", "summary": [
                    {"type": "summary_text", "text": "**Reading the logs**"}]},
                    "2026-10-01T10:00:00Z"),
                self._item({"type": "function_call", "name": "shell",
                            "arguments": '{"command": ["tail", "app.log"]}'}),
                self._item({"type": "function_call_output",
                            "output": "secret output"}),
                self._item({"type": "message", "role": "assistant",
                            "content": [{"type": "output_text",
                                         "text": "Found it."}]}),
            ]
            (day / f"rollout-2026-10-01T10-00-00-{self.THREAD}.jsonl"
             ).write_text("".join(json.dumps(line) + "\n" for line in lines),
                          encoding="utf-8")

            with patch.dict(os.environ, {"CODEX_HOME": temporary_directory}):
                steps = CodexAgent.peep(self.THREAD, Path("/repo"))

        self.assertEqual(
            [(step.kind, step.text) for step in steps],
            [("thinking", "**Reading the logs**"),
             ("tool", "shell: tail app.log"),
             ("text", "Found it.")])
        self.assertEqual(steps[0].timestamp, "2026-10-01T10:00:00Z")

    def test_has_a_session_when_the_thread_has_a_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            day = Path(temporary_directory) / "sessions" / "2026" / "10" / "01"
            day.mkdir(parents=True)
            (day / f"rollout-2026-10-01T10-00-00-{self.THREAD}.jsonl").touch()
            with patch.dict(os.environ, {"CODEX_HOME": temporary_directory}):
                self.assertTrue(
                    CodexAgent.has_session(self.THREAD, Path("/repo")))
                for wrong in ("", "other", "*", f"../01/{self.THREAD}"):
                    self.assertFalse(
                        CodexAgent.has_session(wrong, Path("/repo")), wrong)

    def test_a_thread_not_reported_yet_has_no_steps(self) -> None:
        # Until Codex names its thread, the job row holds Codee's session id.
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(os.environ, {"CODEX_HOME": temporary_directory}):
                self.assertEqual(
                    CodexAgent.peep("codee-session-1", Path("/repo")), [])


class CodexRunCostTest(unittest.TestCase):
    THREAD = "01a03949-7aee-70e0-af79-2b81ba610169"

    def _model(self, model: str) -> dict:
        return {"type": "turn_context", "payload": {"model": model}}

    def _count(self, at: str, total: int, **last: int) -> dict:
        return {"timestamp": at, "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "total_token_usage": {"total_tokens": total},
                "last_token_usage": last}}}

    def _cost_of(self, *lines: dict) -> float | None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            day = Path(temporary_directory) / "sessions" / "2026" / "12" / "22"
            day.mkdir(parents=True)
            (day / f"rollout-2026-12-22T10-00-00-{self.THREAD}.jsonl"
             ).write_text("".join(json.dumps(line) + "\n" for line in lines),
                          encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": temporary_directory}):
                return CodexAgent.run_cost(self.THREAD, Path("/repo"),
                                           "2026-12-22T10:00:00+00:00")

    def test_counts_each_call_of_the_run_once(self) -> None:
        call = self._count("2026-12-22T10:00:01Z", 2,
                           input_tokens=1_000_000, cached_input_tokens=500_000,
                           output_tokens=100_000)
        cost = self._cost_of(
            self._model("gpt-6.3-astra"),
            # A call of an earlier run in the same thread.
            self._count("2026-12-22T09:59:00Z", 1, input_tokens=9_000_000),
            # A repeated count: only the rate limits changed.
            call, call,
            self._model("gpt-6-luna"),
            self._count("2026-12-22T10:00:02Z", 3, input_tokens=100_000,
                        cache_write_input_tokens=100_000, output_tokens=0))

        # Long context: 2 * (0.5 * 8 + 0.5 * 0.4) + 1.5 * 0.1 * 40, and a
        # cache write on the Luna model: 0.1 * 0.10 * 1.25.
        self.assertAlmostEqual(cost, 8.4 + 6.0 + 0.0125)

    def test_a_model_with_no_price_gives_no_cost(self) -> None:
        self.assertIsNone(self._cost_of(
            self._model("gpt-99"),
            self._count("2026-12-22T10:00:01Z", 1, input_tokens=5)))


class CodexContextUsageTest(unittest.TestCase):
    THREAD = "01a03949-7aee-70e0-af79-2b81ba610169"

    def _token_count(self, total: int, window: int) -> dict:
        return {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"total_tokens": total * 10},
            "last_token_usage": {"input_tokens": total - 100,
                                 "cached_input_tokens": total - 1000,
                                 "output_tokens": 100,
                                 "total_tokens": total},
            "model_context_window": window}}}

    def _usage_of(self, *lines: dict) -> object:
        with tempfile.TemporaryDirectory() as temporary_directory:
            day = Path(temporary_directory) / "sessions" / "2026" / "10" / "01"
            day.mkdir(parents=True)
            (day / f"rollout-2026-10-01T10-00-00-{self.THREAD}.jsonl"
             ).write_text("".join(json.dumps(line) + "\n" for line in lines),
                          encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": temporary_directory}):
                return CodexAgent.context_usage(self.THREAD, Path("/repo"))

    def test_reads_the_last_calls_tokens_and_counts_the_compactions(
            self) -> None:
        usage = self._usage_of(
            self._token_count(200000, 258400),
            {"type": "compacted", "payload": {"message": "summary"}},
            {"type": "event_msg", "payload": {"type": "context_compacted"}},
            self._token_count(51863, 258400),
            {"type": "event_msg",
             "payload": {"type": "token_count", "info": None}})

        self.assertEqual((usage.tokens, usage.window, usage.compactions),
                         (51863, 258400, 1))

    def test_a_thread_with_no_model_call_yet_says_nothing(self) -> None:
        self.assertIsNone(self._usage_of(
            {"type": "session_meta", "payload": {"id": self.THREAD}}))
