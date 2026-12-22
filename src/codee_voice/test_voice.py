import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.testclient import TestClient

from codee.lib import agent_requests, attachments, runs_db
from codee.lib.runtime_control import set_paused
from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext
from codee_plugin_abstract.plugin import PluginHost
from codee_voice import api
from codee_voice.api import PREAMBLE
from codee_voice.plugin import VoicePlugin

BASE = "https://codee.example.com"
ANN = {"X-Forwarded-Email": "Ann@Example.com"}
BOB = {"X-Forwarded-Email": "bob@example.com"}
LINK = "link-ann-0123456789abcdef"
PANEL = {"Origin": "chrome-extension://abcdefghijklmnop"}


class Case(unittest.TestCase):
    base = BASE

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.plugin = VoicePlugin()
        self.plugin.data_dir = root / "plugins" / "voice"
        self.context = CodeeMainContext(data_dir=root)
        self.settings = {}
        host = PluginHost(lambda: self.base, lambda: self.settings,
                          self.context)
        app = Starlette(routes=self.plugin.http_routes(host))
        self.http = TestClient(app, base_url=self.base, headers=PANEL)
        agent_requests.init(self.context)

        self.calls = []
        self.gate = threading.Event()
        self.gate.set()
        self.worker = agent_requests.RequestWorker(
            self.run_agent, self.context, lambda: False, lambda: 2)
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                self.worker.tick()
                time.sleep(0.02)
        thread = threading.Thread(target=loop)
        thread.start()
        self.addCleanup(self.drain)
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        self.addCleanup(self.gate.set)

    def drain(self) -> None:
        deadline = time.monotonic() + 10
        while self.worker._running and time.monotonic() < deadline:
            time.sleep(0.02)

    def run_agent(self, message, session_id, model="", agent="", *, label="",
                  resume=False, on_job=None, on_session=None,
                  system_note=""):
        on_job(None)
        on_session(session_id)
        self.calls.append((message, session_id, model, agent, resume))
        self.gate.wait(10)
        return "re: " + message.rsplit("\n\n", 1)[-1]

    def send(self, text="hi", headers=ANN, link=LINK, **body):
        self.http.get("/voice/api/status", params={"link": link},
                      headers=headers)
        return self.http.post("/voice/api/messages", headers=headers,
                              json={"text": text, "link": link, **body})

    def wait(self, message_id, headers=ANN) -> dict:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            body = self.http.get(f"/voice/api/messages/{message_id}",
                                 headers=headers).json()
            if body["status"] not in ("queued", "running"):
                return body
            time.sleep(0.02)
        raise AssertionError("no answer")


class VoiceTest(Case):
    def test_the_card(self) -> None:
        self.assertFalse(self.plugin.ENABLED_BY_DEFAULT)
        self.assertEqual(len(self.plugin.SETTINGS_FIELDS), 5)
        self.assertEqual(self.plugin.DOWNLOAD_LABEL, "Download extension")
        # The button and the setup steps give the same file.
        self.assertIn(f"[Download extension]({self.plugin.DOWNLOAD_URL})",
                      self.plugin.describe({}))

    def test_no_sign_in_header_is_401_on_every_route(self) -> None:
        for method, path in (("GET", "/voice/api/status?link=" + LINK),
                             ("POST", "/voice/api/messages"),
                             ("GET", "/voice/api/messages/x"),
                             ("POST", "/voice/api/messages/x/cancel"),
                             ("POST", "/voice/api/transcribe"),
                             ("POST", "/voice/api/recordings"),
                             ("POST", "/voice/api/speech")):
            response = self.http.request(method, path)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(response.json(), {"error": "Sign in to Codee"})

    def test_a_post_from_another_site_is_403(self) -> None:
        self.http.get("/voice/api/status", params={"link": LINK}, headers=ANN)
        body = json.dumps({"text": "rm -rf", "link": LINK})
        for origin in ("https://evil.example.com", "null", ""):
            for path in ("/voice/api/messages", "/voice/api/messages/x/cancel",
                         "/voice/api/transcribe", "/voice/api/speech",
                         "/voice/api/recordings",
                         "/voice/api/commands/1/result"):
                response = self.http.post(path, content=body, headers={
                    **ANN, "Origin": origin, "Content-Type": "text/plain"})
                self.assertEqual(response.status_code, 403, (origin, path))
                self.assertEqual(response.json(),
                                 {"error": "Cross-site request."})
        with closing(get_db_connection(self.context)) as db:
            queued = db.execute("SELECT COUNT(*) FROM agent_requests"
                                ).fetchone()[0]
        self.assertEqual(queued, 0)
        self.assertEqual(self.send(headers={**ANN, "Origin": BASE})
                         .status_code, 200)

    def test_the_first_user_keeps_the_link(self) -> None:
        status = self.http.get("/voice/api/status", params={"link": LINK},
                               headers=ANN)
        self.assertEqual(status.json(), {"user": "ann@example.com"})
        other = self.http.get("/voice/api/status", params={"link": LINK},
                              headers=BOB)
        self.assertEqual(other.status_code, 403)
        self.assertEqual(self.send(headers=BOB).status_code, 403)
        self.assertEqual(self.http.get("/voice/api/status", params={
            "link": "short"}, headers=ANN).status_code, 400)

    def test_send_read_and_continue(self) -> None:
        self.settings = {"agent": "codex", "model": "gpt-x"}
        first = self.wait(self.send("hi").json()["message_id"])
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(first["answer"], "re: hi")
        message = self.calls[0][0]
        self.assertTrue(message.startswith(PREAMBLE.split("{")[0]))
        self.assertIn(f"--link {LINK}", message)
        self.assertTrue(message.endswith("\n\nhi"))
        self.assertEqual(self.calls[0][2:], ("gpt-x", "codex", False))

        second = self.wait(self.send(
            "more", session_id=first["session_id"]).json()["message_id"])
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertTrue(self.calls[1][4])
        runs = runs_db.recent_runs(main_context=self.context)
        self.assertEqual([run["trigger_type"] for run in runs],
                         ["voice"] * 2)

    def test_the_voice_prompt_goes_between_preamble_and_text(self) -> None:
        first = self.wait(self.send("hi").json()["message_id"])
        empty = self.calls[0][0]
        self.assertEqual(empty.split("\n\n"),
                         [empty.rsplit("\n\n", 1)[0], "hi"])

        self.settings = {"voice_prompt": "  Answer in two sentences.\n"}
        self.wait(self.send("more", session_id=first["session_id"])
                  .json()["message_id"])
        self.assertEqual(self.calls[1][0], empty.rsplit("\n\n", 1)[0]
                         + "\n\nAnswer in two sentences.\n\nmore")

        self.settings = {"voice_prompt": "Use English."}
        self.wait(self.send("again", session_id=first["session_id"])
                  .json()["message_id"])
        self.assertTrue(self.calls[2][0].endswith(
            "\n\nUse English.\n\nagain"))

    def test_the_default_agent_is_pinned(self) -> None:
        self.wait(self.send().json()["message_id"])
        self.assertIn(self.calls[0][3], ("claude_code", "github_copilot",
                                         "codex", "opencode"))

    def test_another_user_cannot_touch_the_message(self) -> None:
        self.gate.clear()
        message_id = self.send().json()["message_id"]
        bob_link = "link-bob-0123456789abcdef"
        for method, path in (("GET", f"/voice/api/messages/{message_id}"),
                             ("POST",
                              f"/voice/api/messages/{message_id}/cancel")):
            self.assertEqual(self.http.request(
                method, path, headers=BOB).status_code, 404)
        session = agent_requests.get(self.context, message_id).session_id
        continued = self.send(headers=BOB, link=bob_link, session_id=session)
        self.assertEqual(continued.status_code, 409)
        cancel = self.http.post(f"/voice/api/messages/{message_id}/cancel",
                                headers=ANN)
        self.assertEqual(cancel.json(), {"cancelled": True})
        self.assertEqual(self.wait(message_id)["status"], "cancelled")

    def test_attached_files_go_with_the_message(self) -> None:
        self.http.get("/voice/api/status", params={"link": LINK}, headers=ANN)
        png = b"\x89PNG" + b"p" * 2048
        response = self.http.post(
            "/voice/api/messages", headers=ANN, data={"text": "look", "link": LINK},
            files=[("files", ("../shot 1.png", png, "image/png")),
                   ("files", ("notes.txt", b"n", "text/plain"))])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.wait(response.json()["message_id"])["status"],
                         "succeeded")
        [folder] = self.plugin.store().recordings_dir.glob("*/")
        self.assertEqual((folder / "1-shot 1.png").read_bytes(), png)
        self.assertEqual((folder / "2-notes.txt").read_bytes(), b"n")
        message = self.calls[0][0]
        self.assertIn("\n\nlook\nThe user attached files", message)
        self.assertIn(f"- {folder / '1-shot 1.png'} (image/png, 2 KB)", message)
        # A file with no text is a message too; too many files are refused.
        only = self.http.post("/voice/api/messages", headers=ANN,
                              data={"link": LINK},
                              files=[("files", ("a.png", png, "image/png"))])
        self.assertEqual(only.status_code, 200, only.text)
        many = self.http.post("/voice/api/messages", headers=ANN,
                              data={"text": "x", "link": LINK},
                              files=[("files", ("a.png", png, "image/png"))] * 6)
        self.assertEqual(many.status_code, 400)
        with mock.patch.object(attachments, "MAX_FILE", 100):
            big = self.http.post("/voice/api/messages", headers=ANN,
                                 data={"text": "x", "link": LINK},
                                 files=[("files", ("a.png", png, "image/png"))])
        self.assertEqual(big.status_code, 413)
        # A chunked body (no Content-Length) is refused before it is read.
        chunked = self.http.post(
            "/voice/api/messages", content=iter([b"--b\r\n"]),
            headers={**ANN, "Content-Type": "multipart/form-data; boundary=b"})
        self.assertEqual(chunked.status_code, 411)

    def test_bad_text_and_pause(self) -> None:
        self.assertEqual(self.send("  ").status_code, 400)
        self.assertEqual(self.send("x" * 8001).status_code, 400)
        set_paused(self.context, True)
        self.assertEqual(self.send().json(),
                         {"error": "Codee is paused. Try again later."})

    def test_an_mcp_request_is_not_a_voice_message(self) -> None:
        message_id = agent_requests.submit(self.context, "ann@example.com",
                                           "hi", provider="codex")
        self.wait_mcp(message_id)
        self.assertEqual(self.http.get(f"/voice/api/messages/{message_id}",
                                       headers=ANN).status_code, 404)
        runs = runs_db.recent_runs(main_context=self.context)
        self.assertEqual(runs[0]["trigger_type"], "mcp")

    def wait_mcp(self, message_id) -> None:
        deadline = time.monotonic() + 10
        while agent_requests.get(self.context, message_id).status in (
                "queued", "running") and time.monotonic() < deadline:
            time.sleep(0.02)


    def test_the_extension_zip_has_this_codee_address(self) -> None:
        response = self.plugin.serve_http(None, "codee-extension.zip", {})
        self.assertEqual(response.media_type, "application/zip")
        with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
            names = archive.namelist()
            config = json.loads(archive.read("codee/config.json"))
            manifest = json.loads(archive.read("codee/manifest.json"))
        self.assertEqual(config, {"codeeUrl": BASE})
        self.assertEqual(manifest["side_panel"]["default_path"], "panel.html")
        self.assertIn("codee/panel.js", names)
        self.assertEqual(names.count("codee/config.json"), 1)
        self.assertIsNone(self.plugin.serve_http(None, "other.zip", {}))


EVENTS = {"version": 1, "duration_ms": 83400, "events": []}
EVENTS_JSON = json.dumps(EVENTS)
VIDEO = b"\x1aE\xdf\xa3" + b"v" * 2048


class RecordingTest(Case):
    def record(self, video=("recording.webm", VIDEO, "video/webm"),
               events=EVENTS_JSON, headers=ANN, link=LINK, **data):
        self.http.get("/voice/api/status", params={"link": link},
                      headers=headers)
        files = {"video": video}
        if events is not None:
            files["events"] = ("events.json", events, "application/json")
        return self.http.post("/voice/api/recordings", headers=headers,
                              files=files, data={"link": link, **data})

    def folders(self) -> list[Path]:
        return sorted(self.plugin.store().recordings_dir.glob("*/"))

    def test_upload_saves_both_files_and_queues_one_turn(self) -> None:
        self.settings = {"voice_prompt": "Be short."}
        response = self.record()
        self.assertEqual(response.status_code, 200, response.text)
        first = self.wait(response.json()["message_id"])
        self.assertEqual(first["status"], "succeeded")
        [folder] = self.folders()
        self.assertRegex(folder.name, r"^\d{8}-\d{6}-[0-9a-f]{6}$")
        self.assertEqual((folder / "recording.webm").read_bytes(), VIDEO)
        self.assertEqual(json.loads((folder / "events.json").read_text()),
                         EVENTS)
        message = self.calls[0][0]
        self.assertIn("\n\nBe short.\n\nThe user sent a screen recording", message)
        self.assertIn(f"Video: {folder / 'recording.webm'} (1:23, 0.0 MB)",
                      message)
        self.assertIn(f"Events: {folder / 'events.json'}", message)
        self.assertIn("codee-browser skill, section Recordings", message)
        self.assertNotIn("Speech language", message)

        second = self.wait(self.record(
            language="en", session_id=first["session_id"]
        ).json()["message_id"])
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertIn("\nSpeech language: en. Transcribe with this language "
                      "set (language parameter), do not detect it.\n",
                      self.calls[1][0])
        self.assertEqual(len(self.folders()), 2)

    def test_refusals(self) -> None:
        cases = [
            ({"video": ("a.mp4", VIDEO, "video/mp4")}, 400),
            ({"video": ("a.webm", b"", "video/webm")}, 400),
            ({"events": "{broken"}, 400),
            ({"events": "[1, 2]"}, 400),
            ({"events": None}, 400),
            ({"language": "EN"}, 400),
            ({"language": "eng"}, 400),
            ({"link": "short"}, 400),
        ]
        for case, status in cases:
            response = self.record(**case)
            self.assertEqual(response.status_code, status, case)
            self.assertTrue(response.json()["error"].endswith("."), case)
        self.assertEqual(self.record(headers=BOB).status_code, 403)
        set_paused(self.context, True)
        self.assertEqual(self.record().status_code, 409)
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.calls, [])

    def test_a_large_body_is_refused_before_it_is_read(self) -> None:
        with mock.patch.object(api, "MAX_VIDEO", 100), \
                mock.patch.object(api, "MAX_EVENTS", 100), \
                mock.patch.object(Request, "form") as form:
            response = self.record(video=("a.webm", b"v" * 70 * 1024,
                                          "video/webm"))
        self.assertEqual((response.status_code, response.json()),
                         (413, {"error": api.TOO_LARGE}))
        form.assert_not_called()
        self.assertEqual(self.folders(), [])

    def test_cleanup_removes_old_recordings(self) -> None:
        store = self.plugin.store()
        old, new = store.new_recording(), store.new_recording()
        (old / "recording.webm").write_bytes(b"x")
        day_ago = time.time() - 25 * 3600
        os.utime(old, (day_ago, day_ago))
        store.cleanup()
        self.assertEqual(self.folders(), [new])


class LocalTest(Case):
    base = "http://localhost:8501"

    def test_loopback_without_header_is_local(self) -> None:
        status = self.http.get("/voice/api/status", params={"link": LINK})
        self.assertEqual(status.json(), {"user": "local"})


class OldDatabaseTest(unittest.TestCase):
    def test_init_adds_the_source_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = CodeeMainContext(data_dir=Path(directory))
            with closing(get_db_connection(context)) as conn, conn:
                conn.execute(
                    "CREATE TABLE agent_requests (id TEXT PRIMARY KEY,"
                    " owner TEXT NOT NULL, message TEXT NOT NULL,"
                    " provider TEXT NOT NULL, model TEXT NOT NULL,"
                    " session_id TEXT NOT NULL, resume INTEGER NOT NULL,"
                    " status TEXT NOT NULL, response TEXT NOT NULL DEFAULT '',"
                    " error TEXT NOT NULL DEFAULT '', job_id INTEGER,"
                    " created_at TEXT NOT NULL)")
                conn.execute(
                    "INSERT INTO agent_requests VALUES ('old', 'ann', 'hi',"
                    " 'codex', '', 's', 0, 'succeeded', 'ok', '', NULL, '')")
            agent_requests.init(context)
            self.assertEqual(agent_requests.get(context, "old").source, "mcp")
            new = agent_requests.submit(context, "ann", "hi", source="voice")
            self.assertEqual(agent_requests.get(context, new).source, "voice")
