import io
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codee import agent_cli
from codee_database import ui_sessions
from codee_main_context.context import (
    CodeeMainContext, Settings, save_settings)


class AgentCliTest(unittest.TestCase):
    def _init(self, argv: list[str]) -> int:
        with patch("sys.argv", ["codee-agent", *argv]):
            return agent_cli.main()

    def test_missing_unzip_warns_in_all_setup_modes(self) -> None:
        for argv, interactive in ((["init"], True),
                                  (["init", "--scaffold-only"], True),
                                  (["init"], False)):
            with self.subTest(argv=argv, interactive=interactive):
                output = io.StringIO()
                with redirect_stderr(output), \
                        patch("codee.init_cli.sys.platform", "linux"), \
                        patch("codee.init_cli.shutil.which", return_value=None), \
                        patch.object(agent_cli, "confirm_overwrite",
                                     return_value=True), \
                        patch.object(agent_cli, "scaffold", return_value=[]), \
                        patch.object(agent_cli.setup_wizard, "run",
                                     return_value=0) as wizard, \
                        patch("sys.stdin.isatty", return_value=interactive):
                    self.assertEqual(self._init(argv), 0)
                self.assertIn("system command 'unzip' is missing",
                              output.getvalue())
                if "--scaffold-only" in argv or not interactive:
                    wizard.assert_not_called()
                else:
                    wizard.assert_called_once()

    def test_init_scaffolds_then_runs_the_wizard(self) -> None:
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary_directory:
            os.chdir(temporary_directory)
            try:
                with patch.object(agent_cli.setup_wizard, "run",
                                  return_value=0) as wizard, \
                        patch("sys.stdin.isatty", return_value=True):
                    self.assertEqual(self._init(["init"]), 0)
                self.assertTrue(Path("AGENTS.md").is_file())
                self.assertTrue(Path("pyproject.toml").is_file())
                self.assertEqual(wizard.call_args.args[1],
                                 agent_cli.DEFAULT_ADMIN_PORT)
            finally:
                os.chdir(original_directory)

    def test_scaffold_only_skips_every_question(self) -> None:
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary_directory:
            os.chdir(temporary_directory)
            try:
                with patch.object(agent_cli.setup_wizard, "run") as wizard, \
                        patch("sys.stdin.isatty", return_value=True):
                    self.assertEqual(self._init(["init", "--scaffold-only"]), 0)
                self.assertTrue(Path("AGENTS.md").is_file())
                wizard.assert_not_called()
            finally:
                os.chdir(original_directory)

    def test_manual_setup_shows_only_the_common_guides(self) -> None:
        for argv, interactive in ((["init", "--scaffold-only"], True),
                                  (["init"], False)):
            with self.subTest(argv=argv, interactive=interactive):
                output = io.StringIO()
                with redirect_stdout(output), \
                        patch.object(agent_cli, "scaffold", return_value=[]), \
                        patch.object(agent_cli, "confirm_overwrite",
                                     return_value=True), \
                        patch("sys.stdin.isatty", return_value=interactive):
                    self.assertEqual(self._init(argv), 0)
                text = output.getvalue()
                self.assertIn(
                    "https://fusebase-dev.github.io/codee/configuration", text)
                self.assertIn(
                    "https://fusebase-dev.github.io/codee/tutorials/updating-skills-through-git",
                    text)
                self.assertNotIn("working-on-tasks-in-jira", text)
                self.assertNotIn("working-on-tasks-in-azure-devops", text)

    def test_a_pipe_still_scaffolds_but_asks_nothing(self) -> None:
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary_directory:
            os.chdir(temporary_directory)
            try:
                with patch.object(agent_cli.setup_wizard, "run") as wizard, \
                        patch("sys.stdin.isatty", return_value=False):
                    self.assertEqual(self._init(["init"]), 0)
                self.assertTrue(Path(".claude/skills").is_dir())
                wizard.assert_not_called()
            finally:
                os.chdir(original_directory)

    def test_declining_the_overwrite_prompt_creates_nothing(self) -> None:
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary_directory:
            os.chdir(temporary_directory)
            try:
                Path("AGENTS.md").write_text("custom")
                with patch("builtins.input", return_value="n"), \
                        patch.object(agent_cli.setup_wizard, "run") as wizard:
                    self.assertEqual(self._init(["init"]), 1)
                self.assertEqual(Path("AGENTS.md").read_text(), "custom")
                self.assertFalse(Path("pyproject.toml").exists())
                wizard.assert_not_called()
            finally:
                os.chdir(original_directory)

    def test_the_port_is_passed_through_to_the_browser_handoff(self) -> None:
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary_directory:
            os.chdir(temporary_directory)
            try:
                with patch.object(agent_cli.setup_wizard, "run",
                                  return_value=0) as wizard, \
                        patch("sys.stdin.isatty", return_value=True):
                    self._init(["init", "--port", "9000"])
                self.assertEqual(wizard.call_args.args[1], 9000)
            finally:
                os.chdir(original_directory)

    def test_interrupting_the_wizard_is_not_a_crash(self) -> None:
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary_directory:
            os.chdir(temporary_directory)
            try:
                with patch.object(agent_cli.setup_wizard, "run",
                                  side_effect=KeyboardInterrupt), \
                        patch("sys.stdin.isatty", return_value=True):
                    self.assertEqual(self._init(["init"]), 130)
            finally:
                os.chdir(original_directory)


class SignInLinkTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.data = self.root / ".codee"
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("CODEE_ADMIN_BASE_URL", "CODEE_PROJECT_ROOT",
                     "CODEE_DATA_DIR"):
            os.environ.pop(name, None)
        agent_cli.load_plugins.cache_clear()
        self.addCleanup(agent_cli.load_plugins.cache_clear)

    def project(self, *on: str) -> None:
        self.data.mkdir(exist_ok=True)
        save_settings(self.data, Settings(enabled_plugins=list(on)))

    def run_command(self, *argv: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["codee-agent", "sign-in-link", *argv]), \
                redirect_stdout(output), redirect_stderr(errors):
            code = agent_cli.main()
        return code, output.getvalue(), errors.getvalue()

    def files(self) -> list[Path]:
        return sorted(self.root.rglob("*"))

    def test_it_prints_a_link_that_works_one_time(self) -> None:
        self.project("microsoft")
        code, output, errors = self.run_command()
        self.assertEqual((code, errors), (0, ""))
        link = re.fullmatch(
            r"Open this link in your browser:\n\n"
            r"http://localhost:8501/sign-in/link\?token=([\w-]{43})\n\n"
            r"It works one time, for 10 minutes, and opens Codee for 1 hour\. "
            r"Do not send it to other people\.\n", output)
        self.assertIsNotNone(link, output)
        token = link[1]
        self.assertNotIn(token.encode(), (self.data / "codee.db").read_bytes())
        with sqlite3.connect(self.data / "codee.db") as conn:
            (expires,), = conn.execute("SELECT expires FROM ui_sessions")
        self.assertAlmostEqual(expires, time.time() + 600, delta=30)
        context = CodeeMainContext(self.data)
        self.assertIsNone(ui_sessions.email(context, token))
        self.assertEqual(ui_sessions.take_link(context, token), "local")
        self.assertIsNone(ui_sessions.take_link(context, token))

    def test_the_address(self) -> None:
        self.project("microsoft")
        self.assertIn("\nhttp://localhost:9000/sign-in/link?token=",
                      self.run_command("--port", "9000")[1])
        os.environ["CODEE_ADMIN_BASE_URL"] = "https://codee.example.com/"
        for argv in ([], ["--port", "9000"]):
            self.assertIn("\nhttps://codee.example.com/sign-in/link?token=",
                          self.run_command(*argv)[1])

    def test_the_address_from_the_env_file_of_the_project(self) -> None:
        self.project("microsoft")
        (self.root / ".env").write_text(
            "CODEE_ADMIN_BASE_URL=https://env.example.com\n")
        # As uv installs Codee: in the .venv of the project.
        packages = self.root / ".venv" / "site-packages"
        packages.parent.mkdir()
        packages.symlink_to(Path(agent_cli.__file__).parents[1])
        done = subprocess.run(
            [sys.executable, "-m", "codee.agent_cli", "sign-in-link"],
            env=os.environ | {"PYTHONPATH": str(packages)},
            capture_output=True, text=True, timeout=60)
        self.assertIn("\nhttps://env.example.com/sign-in/link?token=",
                      done.stdout, done.stderr)

    def test_plugin_off(self) -> None:
        self.project("mcp")
        before = self.files()
        self.assertEqual(self.run_command("--port", "9000"), (
            0, "Codee does not ask for a sign-in. Open http://localhost:9000.\n",
            ""))
        self.assertEqual(self.files(), before)

    def test_it_tells_why_it_cannot_make_a_link(self) -> None:
        def damaged() -> None:
            self.data.mkdir()
            (self.data / "settings.json").write_text('{"credentials": {')

        for prepare, reason in (
                (lambda: None, f"There is no Codee project in {self.root}. Run "
                 "this command in the project folder of Codee.\n"),
                (damaged, "Codee cannot read its settings. Correct "
                 ".codee/settings.json on the Codee host.\n")):
            with self.subTest(reason=reason):
                prepare()
                before = self.files()
                self.assertEqual(self.run_command(), (1, "", reason))
                self.assertEqual(self.files(), before)

    def test_the_plugin_is_on_but_did_not_load(self) -> None:
        self.project("microsoft")
        before = self.files()
        # None: Python raises ImportError for this module.
        with patch.dict("sys.modules", {"codee_microsoft.plugin": None}), \
                self.assertLogs("codee.lib.plugins", "ERROR") as logs:
            code, output, errors = self.run_command()
        self.assertEqual((code, output), (1, ""))
        self.assertIn("its sign-in plugin did not load", errors)
        self.assertIn("codee_microsoft", logs.output[0])
        self.assertEqual(self.files(), before)

    def test_a_busy_database(self) -> None:
        self.project("microsoft")
        busy = sqlite3.OperationalError("database is locked")
        with patch.object(ui_sessions, "create", side_effect=busy):
            self.assertEqual(self.run_command(), (
                1, "", "Codee cannot use its database: database is locked\n"))

    def test_the_help_lists_both_commands(self) -> None:
        output = io.StringIO()
        with patch("sys.argv", ["codee-agent", "--help"]), \
                redirect_stdout(output), self.assertRaises(SystemExit):
            agent_cli.main()
        self.assertRegex(output.getvalue(), r"(?s)\n    init .*\n    sign-in-link ")


if __name__ == "__main__":
    unittest.main()
