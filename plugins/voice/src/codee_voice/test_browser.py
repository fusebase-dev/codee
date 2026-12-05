import base64
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from starlette.applications import Starlette
from starlette.testclient import TestClient

from codee.lib.plugins import LoadedPlugins, sync_plugin_skills
from codee_main_context.context import CodeeMainContext
from codee_plugin_abstract.plugin import PluginHost
from codee_voice import api
from codee_voice.plugin import VoicePlugin

SCRIPT = Path(__file__).parent / "skills" / "codee-browser" / "browser.py"
ANN = {"X-Forwarded-Email": "ann@example.com"}
BOB = {"X-Forwarded-Email": "bob@example.com"}
LINK = "link-ann-0123456789abcdef"
PNG = b"\x89PNG fake"

spec = importlib.util.spec_from_file_location("codee_browser_cli", SCRIPT)
browser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(browser)

RESULTS = {
    "screenshot": {"url": "https://a.example/x", "title": "X", "width": 1280,
                   "height": 720, "dpr": 2,
                   "png": base64.b64encode(PNG).decode()},
    "info": {"url": "https://a.example/x", "title": "X", "userAgent": "UA",
             "language": "en", "platform": "Linux", "width": 1280,
             "height": 720, "captureStart": "12:00:00",
             "requests": [{"method": "GET", "url": "/broken", "status": 500}]
             + [{"method": "GET", "url": f"/r{n}", "status": 200,
                 "type": "xhr", "mime": "application/json", "size": 10,
                 "ms": 5} for n in range(120)]
             + [{"method": "POST", "url": "/net", "error": "net::ERR"}]},
    "console": {"entries": [{"time": 0, "level": "error",
                             "source": "exception", "text": "x" * 900,
                             "url": "https://a.example/app.js", "line": 7}]
                + [{"time": 0, "level": "log", "source": "console",
                    "text": f"m{n}"} for n in range(250)]},
    "query": {"count": 25, "matches": [
        {"tag": "button", "selector": f"#b{n}", "visible": n % 2 == 0,
         "box": {"x": 1, "y": 2, "w": 3, "h": 4}, "text": "t" * 400,
         "attributes": {"type": "submit"}, "html": "h" * 1500}
        for n in range(25)]},
    "structure": {"outline": "\n".join(f"heading h2 #s{n} " + "y" * 90
                                       for n in range(400))},
    "highlight": {"drawn": [1, 2]},
    "clear": {"removed": 2},
}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        plugin = VoicePlugin()
        plugin.data_dir = self.root / "plugins" / "voice"
        self.store = plugin.store()
        host = PluginHost(lambda: "https://codee.example.com", dict,
                          CodeeMainContext(data_dir=self.root))
        self.http = TestClient(Starlette(routes=plugin.http_routes(host)),
                               base_url="https://codee.example.com",
                               headers={"Origin": "chrome-extension://abc"})
        env = mock.patch.dict(os.environ, {"CODEE_DATA_DIR": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        poll = mock.patch.object(api, "POLL_SECONDS", 0.5)
        poll.start()
        self.addCleanup(poll.stop)
        self.seen = []

    def open_panel(self, answer=True) -> None:
        """A fake panel: long polls and answers commands like the extension."""
        self.http.get("/voice/api/status", params={"link": LINK}, headers=ANN)
        if not answer:
            return
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                command = self.http.get("/voice/api/commands",
                                        params={"link": LINK},
                                        headers=ANN).json()["command"]
                if command is None:
                    continue
                self.seen.append(command)
                body = ({"error": "No element matches #none"}
                        if command["args"].get("selector") == "#none"
                        else {"result": RESULTS[command["name"]]})
                self.http.post(f"/voice/api/commands/{command['id']}/result",
                               json=body, headers=ANN)
        thread = threading.Thread(target=loop)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)

    def cli(self, *argv, wait=5) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = browser.main(["--link", LINK, *argv], wait=wait)
        return code, out.getvalue(), err.getvalue()


class CommandsTest(Case):
    def test_each_command(self) -> None:
        self.open_panel()
        code, out, _ = self.cli("screenshot")
        self.assertEqual(code, 0)
        shot = self.root / "plugins" / "voice" / "shots" / "1.png"
        self.assertEqual(shot.read_bytes(), PNG)
        self.assertEqual(out.splitlines(), [
            f"Screenshot: {shot}", "URL: https://a.example/x", "Title: X",
            "Viewport: 1280x720, devicePixelRatio 2"])

        out = self.cli("info")[1].splitlines()
        self.assertIn("User agent: UA", out)
        self.assertIn("(21 more not shown)", out)
        requests = [line for line in out if line.startswith(("GET", "POST"))]
        self.assertEqual(len(requests), 101)
        self.assertEqual(requests[0], "GET 500   0 B 0 ms /broken")
        self.assertTrue(requests[-1].endswith("/net FAILED: net::ERR"))

        out = self.cli("console")[1].splitlines()
        self.assertEqual(out[:2], ["Console entries: 251",
                                   "(51 more not shown)"])
        self.assertEqual(len(out), 202)
        self.assertEqual(out[-1], "00:00:00.000 log console: m249")

        out = self.cli("query", "button")[1].splitlines()
        self.assertEqual(out[0], "Matches: 25")
        self.assertEqual(out[1], "1. button #b0 visible box 1,2 3x4")
        self.assertEqual(out[2], "   text: " + "t" * 300 + "…")
        self.assertEqual(out[4], "   html: " + "h" * 1000 + "…")
        self.assertEqual(out[-1], "(5 more not shown)")
        self.assertEqual(len(out), 1 + 20 * 4 + 1)

        out = self.cli("structure")[1]
        self.assertLess(len(out.encode()), 31 * 1024)
        self.assertTrue(out.rstrip().endswith("more not shown)"))

        code, out, _ = self.cli("highlight", "--selector", "#b1", "--note",
                                "Save")
        self.assertEqual(out, "Drew 2 boxes, numbers: 1, 2.\n")
        self.cli("highlight", "--rect", "10,20,30,40")
        self.assertEqual(self.cli("clear")[1], "Removed 2 boxes.\n")
        self.assertEqual([(c["name"], c["args"]) for c in self.seen[-3:]], [
            ("highlight", {"selector": "#b1", "note": "Save"}),
            ("highlight", {"rect": [10, 20, 30, 40], "note": ""}),
            ("clear", {})])
        self.assertEqual(self.seen[3]["args"], {"selector": "button"})

    def test_a_browser_error_is_exit_1(self) -> None:
        self.open_panel()
        self.assertEqual(self.cli("query", "#none"),
                         (1, "", "No element matches #none\n"))

    def test_panel_not_open(self) -> None:
        started = time.monotonic()
        self.assertEqual(self.cli("screenshot"), (1, "", browser.NOT_OPEN + "\n"))
        self.open_panel(answer=False)
        old = (datetime.now(timezone.utc) - timedelta(seconds=31)).isoformat()
        with self.store.connect() as conn:
            conn.execute("UPDATE links SET last_seen = ?", (old,))
        self.assertEqual(self.cli("console")[0], 1)
        self.assertLess(time.monotonic() - started, 1)

    def test_time_out(self) -> None:
        self.open_panel(answer=False)
        self.assertEqual(self.cli("clear", wait=1), (
            1, "", "The browser did not answer in 1 seconds.\n"))
        # The panel does not get a command nobody waits for.
        self.assertIsNone(self.store.claim_command(LINK))

    def test_another_user(self) -> None:
        self.open_panel(answer=False)
        commands = self.http.get("/voice/api/commands", params={"link": LINK},
                                 headers=BOB)
        self.assertEqual(commands.status_code, 403)
        with self.store.connect() as conn:
            conn.execute("INSERT INTO commands (link, name, args, status,"
                         " created) VALUES (?, 'clear', '{}', 'sent', ?)",
                         (LINK, datetime.now(timezone.utc).isoformat()))
        result = self.http.post("/voice/api/commands/1/result",
                                json={"result": {}}, headers=BOB)
        self.assertEqual(result.status_code, 403)
        self.assertEqual(self.http.post("/voice/api/commands/9/result",
                                        json={}, headers=ANN).status_code, 404)
        self.assertEqual(self.http.post("/voice/api/commands/1/result",
                                        json={"result": {"removed": 0}},
                                        headers=ANN).json(), {"ok": True})
        self.assertEqual(self.http.post("/voice/api/commands/1/result",
                                        json={"result": {}},
                                        headers=ANN).status_code, 409)

    def test_cleanup(self) -> None:
        self.open_panel(answer=False)
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        with self.store.connect() as conn:
            conn.execute("INSERT INTO commands (link, name, args, status,"
                         " created) VALUES (?, 'clear', '{}', 'done', ?)",
                         (LINK, old))
        shot = self.store.save_shot(1, PNG)
        os.utime(shot, (0, 0))
        self.http.get("/voice/api/commands", params={"link": LINK},
                      headers=ANN)
        self.assertFalse(shot.exists())
        with self.store.connect() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM commands").fetchone()[0], 0)


class SkillTest(Case):
    def test_linked_and_runs_with_plain_python_from_any_folder(self) -> None:
        project = self.root / "project"
        skills = project / ".claude" / "skills"
        installed, errors = sync_plugin_skills(
            skills, LoadedPlugins(plugins=[VoicePlugin()]))
        self.assertEqual((installed, errors), ({"codee-browser": "voice"}, []))
        self.assertEqual((skills / "codee-browser").resolve(), SCRIPT.parent)

        # No CODEE_DATA_DIR: the link path leads to <project>/.codee.
        voice = VoicePlugin()
        voice.data_dir = project / ".codee" / "plugins" / "voice"
        voice.store().claim_link(LINK, "ann@example.com")
        env = {k: v for k, v in os.environ.items() if k != "CODEE_DATA_DIR"}

        def panel():
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if command := voice.store().claim_command(LINK):
                    voice.store().finish(command["id"], {"removed": 3}, "")
                    return
                time.sleep(0.05)
        thread = threading.Thread(target=panel)
        thread.start()
        self.addCleanup(thread.join)
        done = subprocess.run(
            ["python3", str(skills / "codee-browser" / "browser.py"),
             "--link", LINK, "clear"], env=env, cwd=tempfile.gettempdir(),
            capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout, done.stderr),
                         (0, "Removed 3 boxes.\n", ""))

    def test_the_preamble_names_the_project_link(self) -> None:
        with mock.patch.dict(os.environ, {"CODEE_PROJECT_ROOT": "/p"}):
            text = api.message_text("hi", LINK)
        self.assertIn("python3 /p/.claude/skills/codee-browser/browser.py "
                      f"--link {LINK}", text)


class ConsoleLineTest(unittest.TestCase):
    def test_browser_entry_without_line(self):
        # Chrome log entries (404, CORS) often have a URL but no line.
        out = browser.show_console({"entries": [
            {"time": 0, "level": "error", "source": "browser",
             "text": "404", "url": "https://a.example/nope", "line": ""}]})
        self.assertEqual(out[-1], "00:00:00.000 error browser: 404"
                                  " (https://a.example/nope)")


if __name__ == "__main__":
    sys.exit(unittest.main())
