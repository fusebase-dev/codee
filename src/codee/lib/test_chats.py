import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from starlette.datastructures import Headers, UploadFile

from codee_agent_abstract.provider import (
    AbstractCodingAgent, PeepEntry, skill_file_prompt)
from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext, CodingAgent

from codee.coding_agents import CODING_AGENTS
from codee.lib import agent_requests, chats, runs_db
from codee.lib.runtime_control import set_paused
from codee.lib.web_access import LOCAL_USER

ANN, BOB = "ann@example.com", "bob@example.com"
FROM_ANN = chats.SENDER.format(ANN)


def upload(name: str, content: bytes = b"x" * 2048,
           content_type: str = "image/png") -> UploadFile:
    return UploadFile(io.BytesIO(content), size=len(content), filename=name,
                      headers=Headers({"content-type": content_type}))


class FakeAgent(AbstractCodingAgent):
    """An agent whose sessions are in memory. It takes a note, as Claude Code."""
    TAKES_SYSTEM_NOTE = True
    sessions: dict[str, list[PeepEntry]] = {}

    def run(self, *args, **kwargs) -> str:
        raise NotImplementedError

    @classmethod
    def has_session(cls, session_id, cwd):
        return session_id in cls.sessions

    @classmethod
    def peep(cls, session_id, cwd, limit=10):
        return cls.sessions.get(session_id, [])[-limit:]


class FileAgent(FakeAgent):
    """An agent with no slash commands and no note, as Codex."""
    TAKES_SYSTEM_NOTE = False

    def skill_prompt(self, slug, path, argument="", argument_name=""):
        return skill_file_prompt(path, self._cwd, argument, argument_name)


class ChatCase(unittest.TestCase):
    """The queue and a worker that runs a fake agent."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.context = CodeeMainContext(data_dir=self.root)
        for patcher in (
                patch.dict("os.environ", CODEE_PROJECT_ROOT=str(self.root)),
                patch.object(FakeAgent, "sessions", {}),
                patch.dict(CODING_AGENTS, {
                    CodingAgent.CLAUDE_CODE: FakeAgent,
                    CodingAgent.CODEX: FileAgent})):
            patcher.start()
            self.addCleanup(patcher.stop)
        chats._settled_steps.cache_clear()
        # (text, session, resume) of each start of the agent.
        self.calls: list[tuple[str, str, bool]] = []
        self.models: list[str] = []
        self.notes: list[str] = []
        self.gate = threading.Event()
        self.gate.set()
        # What the agent does: the session that it opens, and its failure.
        self.opens_session = True
        self.own_session = ""
        self.error: Exception | None = None
        self.worker = agent_requests.RequestWorker(
            self.run_agent, self.context, lambda: False, lambda: 5)
        agent_requests.init(self.context)
        self.addCleanup(self.finish)

    def run_agent(self, message, session_id, model="", agent="", *, label="",
                  resume=False, on_job=None, on_session=None,
                  system_note=""):
        self.calls.append((message, session_id, resume))
        self.models.append(model)
        self.notes.append(system_note)
        on_job(None)
        opened = self.own_session or session_id
        if self.opens_session:
            on_session(opened)
            self.log(opened, "tool", f"Bash: {len(self.calls)}")
        self.gate.wait(10)
        if not self.opens_session:
            raise runs_db.JobKilled()
        if self.error:
            raise self.error
        self.log(opened, "text", f"answer {len(self.calls)}")
        return f"answer {len(self.calls)}"

    @staticmethod
    def log(session_id: str, kind: str, text: str) -> None:
        FakeAgent.sessions.setdefault(session_id, []).append(
            PeepEntry(kind, text, agent_requests.now_iso()))

    def finish(self) -> None:
        self.gate.set()
        self.wait_until(lambda: not self.worker._running)

    def wait_until(self, condition) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def send(self, text: str, chat_id: str = "", **values) -> str:
        return chats.send(self.context, ANN, text, chat_id, **values)

    def ask(self, text: str, chat_id: str = "", **values) -> str:
        """Send a message and wait for the end of its agent."""
        chat_id = self.send(text, chat_id, **values)
        self.worker.tick()
        self.finish()
        return chat_id

    def start(self, text: str, chat_id: str = "") -> str:
        """Send a message whose agent works until ``finish``."""
        count = len(self.calls)
        self.gate.clear()
        chat_id = self.send(text, chat_id)
        self.worker.tick()
        self.wait_until(lambda: len(self.calls) > count)
        if self.opens_session:
            self.wait_until(lambda: self.last(chat_id)["steps"])
        return chat_id

    def chat(self, chat_id: str, user: str = ANN) -> dict:
        return chats.get_chat(self.context, user, chat_id)

    def last(self, chat_id: str) -> dict:
        return self.chat(chat_id)["messages"][-1]

    def paths(self, message_id: str) -> list[str]:
        """Where the files of a message are."""
        [[files]] = self.execute(
            "SELECT files FROM agent_requests WHERE id = ?", message_id)
        return [file["path"] for file in json.loads(files)]

    def assert_refused(self, reason: str, action, *args, **values) -> None:
        with self.assertRaisesRegex(chats.ChatError, reason):
            action(self.context, *args, **values)

    def execute(self, query: str, *values) -> list[tuple]:
        with closing(get_db_connection(self.context)) as conn, conn:
            return conn.execute(query, values).fetchall()


class ConversationTest(ChatCase):
    def test_the_second_message_continues_the_session(self) -> None:
        chat_id = self.ask("Why?\nSecond line")
        self.ask("And now?", chat_id, model="opus")
        (_, first, resumed), (text, second, continued) = self.calls
        self.assertEqual((text, second), ("And now?", first))
        self.assertEqual((resumed, continued), (False, True))
        chat = self.chat(chat_id)
        self.assertEqual(
            {key: chat[key] for key in chat if key != "messages"},
            {"id": chat_id, "title": "Why?", "owner": ANN,
             "agent": "claude_code", "model": "opus", "session_id": first,
             "read_only": ""})
        question, answer = chat["messages"][2:]
        self.assertEqual(question, {
            "id": f"{answer['id']}-q", "role": "user", "text": "And now?",
            "files": []})
        self.assertTrue(answer.pop("started_at"))
        self.assertEqual(answer, {
            "id": answer["id"], "role": "assistant", "status": "done",
            "text": "answer 2", "error": "", "seconds": 0,
            "steps": [{"kind": "tool", "text": "Bash: 2"}]})

    def test_an_agent_that_names_its_own_session(self) -> None:
        self.own_session = "codex-thread"
        chat_id = self.ask("hi")
        self.ask("more", chat_id)
        self.assertEqual(self.calls[1], ("more", "codex-thread", True))

    def test_a_session_that_opens_after_the_next_message_is_sent(self) -> None:
        self.opens_session = False
        chat_id = self.start("hi")
        chats.stop(self.context, ANN, chat_id)
        self.send("more", chat_id)
        # The stopped agent tells its session at the last moment.
        self.execute("UPDATE agent_requests SET session_id = 'late'"
                     " WHERE id = ?", chat_id)
        self.log("late", "tool", "Bash")
        self.finish()
        self.worker.tick()
        self.finish()
        self.assertEqual(self.calls[1][1:], ("late", True))

    def test_stop_before_the_session_exists(self) -> None:
        self.opens_session = False
        chat_id = self.start("first\nline two")
        chats.stop(self.context, ANN, chat_id)
        self.finish()
        self.assertEqual(self.last(chat_id)["status"], "stopped")
        self.opens_session = True
        self.ask("second", chat_id)
        text, session_id, resumed = self.calls[1]
        self.assertEqual(text, (
            "Earlier messages of the user in this chat. They were stopped or"
            " they failed, so the user does not want them now. Do not do them,"
            " unless the message now asks for it:\n> first\n> line two"
            "\n\nThe message now:\nsecond"))
        self.assertFalse(resumed)
        self.assertNotEqual(session_id, self.calls[0][1])
        # The agent has it now.
        self.ask("third", chat_id)
        self.assertEqual(self.calls[2], ("third", session_id, True))

    def test_stop_after_the_session_exists(self) -> None:
        chat_id = self.start("first")
        chats.stop(self.context, ANN, chat_id)
        self.finish()
        self.ask("second", chat_id)
        self.assertEqual(self.calls[1], ("second", self.calls[0][1], True))

    def test_stop_in_the_queue(self) -> None:
        chat_id = self.send("first")
        self.assertEqual(self.last(chat_id)["status"], "queued")
        self.assertTrue(self.last(chat_id)["started_at"])
        chats.stop(self.context, ANN, chat_id)
        answer = self.last(chat_id)
        self.assertEqual((answer["status"], answer["seconds"]),
                         ("stopped", None))
        self.ask("second", chat_id)
        self.assertIn("> first", self.calls[0][0])

    def test_the_next_message_waits_for_the_stopped_agent(self) -> None:
        chat_id = self.start("first")
        chats.stop(self.context, ANN, chat_id)
        self.send("second", chat_id)
        other = self.send("other chat")
        self.worker.tick()
        self.wait_until(lambda: len(self.calls) == 2)
        self.assertEqual(self.last(chat_id)["status"], "queued")
        self.assertEqual(self.last(other)["status"], "running")
        self.finish()
        self.worker.tick()
        self.finish()
        self.assertEqual(self.last(chat_id)["status"], "done")

    def test_the_session_is_gone_after_an_answer(self) -> None:
        chat_id = self.ask("first")
        self.send("second", chat_id)
        FakeAgent.sessions.clear()
        self.worker.tick()
        self.finish()
        self.assertEqual(len(self.calls), 1)
        answer = self.last(chat_id)
        self.assertEqual((answer["status"], answer["error"]),
                         ("failed", chats.NO_SESSION))
        self.assertEqual(self.chat(chat_id)["read_only"], "no_session")
        self.assert_refused("does not remember", chats.send, ANN, "x", chat_id)
        self.assert_refused("does not remember", chats.send_again, ANN,
                            chat_id)

    def test_the_agent_stays_the_same(self) -> None:
        chat_id = self.ask("first")
        with patch.object(chats, "load_settings") as settings:
            settings.return_value.coding_agent = CodingAgent.CODEX
            self.ask("second", chat_id)
            other = self.ask("other")
        self.assertEqual(self.chat(chat_id)["agent"], "claude_code")
        self.assertEqual(self.chat(other)["agent"], "codex")

    def test_the_selected_agent(self) -> None:
        with patch.object(chats, "installed_coding_agents",
                          return_value=[CodingAgent.CLAUDE_CODE,
                                        CodingAgent.CODEX]):
            self.assertEqual(chats.chat_agents(self.context),
                             ["claude_code", "codex"])
            chat_id = self.ask("first", agent="codex")
            # A chat keeps its agent.
            self.ask("second", chat_id, agent="claude_code")
            self.assert_refused("cannot run", chats.send, ANN, "x",
                                agent="opencode")
        self.assertEqual(self.chat(chat_id)["agent"], "codex")


class PromptTest(ChatCase):
    def setUp(self) -> None:
        super().setUp()
        for slug in ("planner", "codex-only"):
            folder = self.root / ".claude" / "skills" / slug
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(
                "---\nargument-hint: <STORY_ID>\n---\nPlan.")
        (self.root / ".claude" / "skills" / "empty").mkdir()

    def stop_early(self, text: str, **values) -> str:
        chat_id = self.send(text, **values)
        chats.stop(self.context, ANN, chat_id)
        return chat_id

    def test_a_stopped_skill_command_does_not_start_again(self) -> None:
        chat_id = self.stop_early("/planner NIM-1")
        self.ask("Only read it", chat_id)
        self.assertTrue(self.calls[0][0].startswith("Earlier messages"))
        self.assertIn("\n> /planner NIM-1\n", self.calls[0][0])

    def test_a_failed_skill_command_does_not_start_again(self) -> None:
        # Claude Code writes the API error into the session as a text.
        self.error = RuntimeError("Claude CLI exited 1: API Error: 529")

        refused = []

        def refuse(message, session_id, *args, **kwargs):
            refused.append(session_id)
            self.log(session_id, "text", "API Error: 529")
            raise self.error
        with patch.object(self.worker, "run_agent", refuse):
            chat_id = self.ask("/planner NIM-1")
        self.error = None
        self.ask("Only read it", chat_id)
        text, session_id, resumed = self.calls[0]
        self.assertIn("\n> /planner NIM-1\n", text)
        # The old session has only the command, and the agent would do it.
        self.assertFalse(resumed)
        self.assertNotIn(session_id, refused)

    def test_an_answer_without_steps_is_not_quoted(self) -> None:
        # OpenCode 1.19.6: Codee cannot read the steps.
        with patch.object(FakeAgent, "peep", return_value=[]):
            chat_id = self.ask("first")
            self.ask("second", chat_id)
        self.assertEqual(self.calls[1], ("second", self.calls[0][1], True))

    def test_a_skill_command_has_no_quote(self) -> None:
        chat_id = self.stop_early("hi")
        self.ask("/planner NIM-1\ncontinue", chat_id)
        self.assertEqual(self.calls[0][0], "/planner NIM-1\ncontinue")

    def test_a_skill_command_for_an_agent_without_them(self) -> None:
        with patch.object(chats, "load_settings") as settings:
            settings.return_value.coding_agent = CodingAgent.CODEX
            self.ask("/planner NIM-1")
        self.assertEqual(self.calls[0][0], (
            f"{FROM_ANN}\n\nRead .claude/skills/planner/SKILL.md and follow its "
            "instructions exactly. STORY_ID = NIM-1"))

    def test_other_texts_go_as_they_are(self) -> None:
        texts = ["/home/ann/app is slow", "/empty x", "/unknown", "/../x y",
                 "run /planner", "a\n\n b"]
        with patch.object(chats, "load_settings") as settings:
            settings.return_value.coding_agent = CodingAgent.CODEX
            for text in texts:
                self.ask(text)
        self.assertEqual([call[0] for call in self.calls],
                         [f"{FROM_ANN}\n\n{text}" for text in texts])

    def test_the_sender_is_not_in_the_arguments_of_a_skill(self) -> None:
        texts = ["/planner", "/planner NIM-1", "hi"]
        for text in texts:
            self.ask(text)
        self.assertEqual([call[0] for call in self.calls], texts)
        self.assertEqual(self.notes, [FROM_ANN] * 3)
        self.assertIn(ANN, FROM_ANN)

    def test_the_sender_when_a_session_continues(self) -> None:
        self.ask("second", self.ask("first"))
        self.assertEqual(self.notes, [FROM_ANN] * 2)
        with patch.object(chats, "load_settings") as settings:
            settings.return_value.coding_agent = CodingAgent.CODEX
            chat_id = self.ask("first")
        self.ask("second", chat_id)
        # The session keeps the first message, so one time is enough.
        self.assertEqual([call[0] for call in self.calls[2:]],
                         [f"{FROM_ANN}\n\nfirst", "second"])
        self.assertEqual(self.notes[2:], ["", ""])
        # The chat shows only the text of the user.
        self.assertEqual(self.chat(chat_id)["messages"][0]["text"], "first")

    def test_no_sender_without_a_sign_in_proxy(self) -> None:
        for agent in (CodingAgent.CLAUDE_CODE, CodingAgent.CODEX):
            with patch.object(chats, "load_settings") as settings:
                settings.return_value.coding_agent = agent
                chats.send(self.context, LOCAL_USER, "hi")
            self.worker.tick()
            self.finish()
        self.assertEqual([call[0] for call in self.calls], ["hi", "hi"])
        self.assertEqual(self.notes, ["", ""])

    def test_a_dash_is_not_an_option(self) -> None:
        self.ask("--version")
        self.assertEqual(self.calls[0][0], "\n--version")

    def test_files(self) -> None:
        intro = "The user attached files to this message. Read them:"
        chat_id = self.ask("", files=[upload("a.png")])
        folder = self.root / "chat_files" / chat_id / chat_id
        self.assertEqual((folder / "1-a.png").read_bytes(), b"x" * 2048)
        chat = self.chat(chat_id)
        self.assertEqual(chat["title"], "a.png")
        self.assertEqual(chat["messages"][0]["files"], ["a.png"])
        command = self.ask("/planner NIM-1", files=[upload("b.png")])
        stopped = self.stop_early("look", files=[upload("c.png")])
        self.ask("go on", stopped)
        self.assertEqual(self.calls[0][0],
                         f"{intro}\n- {folder}/1-a.png (image/png, 2 KB)")
        self.assertEqual(
            self.calls[1][0], f"/planner NIM-1\n\n{intro}\n"
            f"- {self.paths(command)[0]} (image/png, 2 KB)")
        self.assertIn(f"> look\n>\n> {intro}\n> - {self.paths(stopped)[0]}",
                      self.calls[2][0])

    def test_a_file_name_cannot_leave_the_folder(self) -> None:
        names = ["../../a.png", "..", "/etc/passwd", "a\nb?.png",
                 "я" * 200 + ".docx"]
        chat_id = self.send("hi", files=[upload(name) for name in names])
        folder = self.root / "chat_files" / chat_id / chat_id
        self.assertEqual(
            self.paths(chat_id),
            [f"{folder}/{name}" for name in (
                "1-a.png", "2-file", "3-passwd", "4-a_b_.png",
                "5-" + "я" * 55 + ".docx")])
        self.assertEqual(len(list(folder.iterdir())), 5)

    def test_a_refused_message_leaves_no_files(self) -> None:
        chat_id = self.send("one")
        self.assert_refused("still answers", chats.send, ANN, "two", chat_id,
                            files=[upload("a.png")])
        # The same when another tab sends after the checks.
        chats.stop(self.context, ANN, chat_id)
        save = chats.attachments.save

        def save_slowly(*args):
            saved = save(*args)
            self.send("faster", chat_id)
            return saved
        with patch.object(chats.attachments, "save", save_slowly):
            self.assert_refused("still answers", chats.send, ANN, "two",
                                chat_id, files=[upload("a.png")])
        self.assertEqual(
            list((self.root / "chat_files").glob("*/*")), [])

    def test_old_files_are_deleted(self) -> None:
        old, used, again = (self.ask("", files=[upload("a.png")])
                            for _ in range(3))
        self.execute("UPDATE agent_requests SET created_at = ?",
                     (datetime.now(timezone.utc)
                      - timedelta(days=31)).isoformat())
        self.ask("a new message with no files", used)
        self.assertTrue(Path(self.paths(old)[0]).is_file())
        self.ask("", again, files=[upload("b.png")])
        self.assertEqual(
            [Path(self.paths(chat_id)[0]).is_file()
             for chat_id in (old, used, again)], [False, True, True])
        self.assertEqual(self.chat(old)["messages"][0]["files"], ["a.png"])

    def test_the_oldest_quotes_go_first_when_the_text_is_too_large(
            self) -> None:
        chat_id = self.stop_early("old " + "я" * 29_000)
        for text in ("new " + "я" * 29_000, "я" * 29_000):
            self.send(text, chat_id)
            if text.startswith("new"):
                chats.stop(self.context, ANN, chat_id)
        self.worker.tick()
        self.finish()
        prompt = self.calls[0][0]
        self.assertLess(len(prompt.encode()), chats.MAX_PROMPT_BYTES)
        self.assertNotIn("> old", prompt)
        self.assertIn("> new", prompt)

    def test_the_largest_message_fits_alone(self) -> None:
        chat_id = self.stop_early("old")
        self.ask("😀" * chats.MAX_TEXT, chat_id)
        self.assertEqual(self.calls[0][0], "😀" * chats.MAX_TEXT)

    def test_the_run_has_both_texts(self) -> None:
        chat_id = self.stop_early("first")
        self.ask("second", chat_id)
        run, = runs_db.recent_runs(main_context=self.context)
        self.assertEqual((run["trigger_type"], run["message"], run["status"]),
                         ("chat", "second", "succeeded"))
        self.assertEqual(run["user_message"], self.calls[0][0])
        self.assertEqual(run["session_id"], self.calls[0][1])


class RefusedTest(ChatCase):
    def test_messages_that_are_not_accepted(self) -> None:
        for reason, text, values in (
                ("Write a message", " \n", {}),
                ("too long", "x" * 30_001, {}),
                ("cannot read", "a\0b", {}),
                ("model code", "hi", {"model": "--help"}),
                ("does not exist", "hi", {"chat_id": "nope"})):
            self.assert_refused(reason, chats.send, ANN, text, **values)
        self.assertEqual(self.execute("SELECT * FROM agent_requests"), [])
        self.send("x" * 30_000)

    def test_paused(self) -> None:
        self.error = RuntimeError("boom")
        chat_id = self.ask("hi")
        set_paused(self.context, True)
        self.assert_refused("is paused", chats.send, ANN, "hi")
        self.assert_refused("is paused", chats.send_again, ANN, chat_id)

    def test_one_open_message(self) -> None:
        chat_id = self.start("first")
        self.assert_refused("still answers", chats.send, ANN, "x", chat_id)
        self.assert_refused("still answers", chats.send_again, ANN, chat_id)

    def test_two_sends_at_the_same_time(self) -> None:
        chat_id = self.ask("first")
        last = agent_requests.get(self.context, chat_id)
        together = threading.Barrier(2)

        def ready(*_):
            together.wait(10)  # both found the chat ready
            return last

        def attempt(text: str) -> str:
            try:
                return self.send(text, chat_id)
            except chats.ChatError as exc:
                return str(exc)
        with patch.object(chats, "_last_if_ready", ready), \
                ThreadPoolExecutor(2) as pool:
            results = set(pool.map(attempt, ["a", "b"]))
        self.assertEqual(results, {chat_id, chats.STILL_OPEN})

    def test_another_user_can_only_read(self) -> None:
        chat_id = self.start("first")
        self.assertEqual(self.chat(chat_id, BOB)["read_only"], "other_owner")
        self.assertEqual(len(self.chat(chat_id, BOB)["messages"]), 2)
        for action, *values in ((chats.send, "x", chat_id),
                                (chats.stop, chat_id),
                                (chats.send_again, chat_id)):
            self.assert_refused(f"chat of {ANN}", action, BOB, *values)
        self.assertEqual(self.last(chat_id)["status"], "running")

    def test_only_chats_are_read(self) -> None:
        request = agent_requests.submit(self.context, ANN, "x", "codex")
        for wanted in ("", request, "nope"):
            self.assertIsNone(self.chat(wanted))
        self.assertEqual(chats.list_chats(self.context, ANN), [])

    def test_mcp_cannot_continue_a_chat(self) -> None:
        self.ask("first")
        with self.assertRaisesRegex(agent_requests.RequestError, "Unknown"):
            agent_requests.submit(self.context, ANN, "x",
                                  session_id=self.calls[0][1])


class EndTest(ChatCase):
    def assert_failed(self, chat_id: str, reason: str) -> None:
        answer = self.last(chat_id)
        self.assertEqual(answer["status"], "failed")
        self.assertIn(reason, answer["error"])
        ended = agent_requests.chat_messages(self.context, chat_id)[-1]
        self.assertTrue(ended.finished_at)

    def test_kill_on_the_dashboard(self) -> None:
        self.error = runs_db.JobKilled()
        self.assert_failed(self.ask("hi"), "Killed from the dashboard")

    def test_a_restart(self) -> None:
        chat_id = self.start("hi")
        with patch.object(threading.Thread, "start"):
            self.worker.start()
        self.assert_failed(chat_id, "restarted")

    def test_a_restart_continues_a_running_answer(self) -> None:
        chat_id = self.start("hi")
        session = self.calls[-1][1]
        self.execute("UPDATE agent_requests SET job_id = 7")
        restarted = agent_requests.RequestWorker(
            self.run_agent, self.context, lambda: False, lambda: 5)
        with patch.object(restarted, "_run_forever"):
            restarted.start({7: {"session_id": session}})
        self.finish()
        self.wait_until(lambda: not restarted._running)
        self.assertEqual(self.calls[-1],
                         (runs_db.RESUME_PROMPT, session, True))
        self.assertEqual(self.last(chat_id)["status"], "done")

    def test_too_long_in_the_queue_without_an_executor(self) -> None:
        chat_id = self.send("hi")
        with patch.object(agent_requests, "QUEUE_LIMIT", timedelta(0)):
            self.assert_failed(chat_id, "No agent became free")

    def test_too_long_at_work(self) -> None:
        chat_id = self.start("hi")
        with patch.object(agent_requests, "ANSWER_LIMIT", timedelta(0)):
            self.assert_failed(chat_id, "took too long")

    def test_stop_is_not_a_failure(self) -> None:
        chat_id = self.start("hi")
        chats.stop(self.context, ANN, chat_id)
        self.finish()
        answer = self.last(chat_id)
        self.assertEqual((answer["status"], answer["error"],
                          answer["seconds"], answer["text"]),
                         ("stopped", "", 0, ""))
        self.assert_refused("Only a failed", chats.send_again, ANN, chat_id)
        chats.stop(self.context, ANN, chat_id)

    def test_send_again(self) -> None:
        self.error = RuntimeError("no such model")
        chat_id = self.ask("hi", model="wrong", files=[upload("a")])
        self.assert_failed(chat_id, "no such model")
        self.error = None
        chats.send_again(self.context, ANN, chat_id, "right")
        answer = self.last(chat_id)
        self.assertEqual((answer["status"], answer["error"],
                          answer["seconds"]), ("queued", "", None))
        self.worker.tick()
        self.finish()
        chat = self.chat(chat_id)
        self.assertEqual([part["id"] for part in chat["messages"]],
                         [f"{chat_id}-q", chat_id])
        self.assertEqual(chat["messages"][1]["status"], "done")
        self.assertEqual(self.models, ["wrong", "right"])
        # Same text and files, in the session that the first attempt opened.
        self.assertEqual(self.calls[1], (*self.calls[0][:2], True))
        self.assert_refused("Only a failed", chats.send_again, ANN, chat_id)

    def test_the_default_model_is_named_when_a_session_continues(self) -> None:
        # Without the name, the session keeps the model of the message before.
        with patch.object(FakeAgent, "default_model", return_value="opus"):
            chat_id = self.ask("one")
            self.ask("two", chat_id, model="haiku")
            self.ask("three", chat_id)
        self.assertEqual(self.models, ["", "haiku", "opus"])
        self.assertEqual(self.chat(chat_id)["model"], "")

    def test_send_again_after_the_files_are_deleted(self) -> None:
        self.opens_session = False
        chat_id = self.ask("", files=[upload("a.png")])
        Path(self.paths(chat_id)[0]).unlink()
        chats.send_again(self.context, ANN, chat_id)
        self.worker.tick()
        self.finish()
        self.assert_failed(chat_id, chats.FILES_DELETED)
        # The agent does not look for the deleted file.
        self.ask("here it is", chat_id, files=[upload("b.png")])
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.calls[1][0].startswith("here it is\n\nThe user"))

    def test_send_the_second_message_again(self) -> None:
        chat_id = self.ask("first")
        self.error = RuntimeError("boom")
        self.ask("second", chat_id)
        self.error = None
        chats.send_again(self.context, ANN, chat_id)
        self.worker.tick()
        self.finish()
        self.assertEqual([part["status"] for part
                          in self.chat(chat_id)["messages"][1::2]],
                         ["done", "done"])
        self.assertEqual(self.calls[2], ("second", self.calls[0][1], True))


class ListTest(ChatCase):
    def test_own_chats_newest_first(self) -> None:
        first = self.ask("first " + "x" * 500)
        second = self.ask("second")
        chats.send(self.context, BOB, "not mine")
        self.assertEqual([(chat["id"], chat["status"]) for chat in
                          chats.list_chats(self.context, ANN)],
                         [(second, "done"), (first, "done")])
        self.send("again", first)
        newest, other = chats.list_chats(self.context, ANN)
        self.assertEqual((newest["id"], newest["status"]), (first, "queued"))
        self.assertTrue(newest["title"].endswith("x …"))
        self.assertLess(other["updated_at"], newest["updated_at"])
        self.assertEqual(
            chats.list_chats(self.context, ANN, limit=1, offset=1), [other])

    def test_no_query_reads_all_messages(self) -> None:
        chat_id = self.ask("a")
        queries: list[str] = []

        def connect(context):
            conn = get_db_connection(context)
            conn.set_trace_callback(queries.append)
            return conn
        with patch.object(agent_requests, "get_db_connection", connect), \
                patch.object(chats, "get_db_connection", connect):
            self.ask("b", chat_id)
            self.chat(chat_id)
            chats.list_chats(self.context, ANN)
            agent_requests.submit(self.context, ANN, "x", "codex")
        queries = [query for query in queries if query.startswith(
            ("SELECT", "UPDATE", "DELETE")) and "agent_requests" in query]
        self.assertGreater(len(queries), 10)
        for query in queries:
            plan = str(self.execute(f"EXPLAIN QUERY PLAN {query}"))
            self.assertNotIn("SCAN agent_requests", plan, query)


class StepsTest(ChatCase):
    def test_the_session_is_read_once_for_ended_messages(self) -> None:
        chat_id = self.ask("a")
        self.ask("b", chat_id)
        with patch.object(FakeAgent, "peep", wraps=FakeAgent.peep) as peep, \
                patch.object(chats, "STEPS_SETTLE", timedelta(0)):
            for _ in range(3):
                steps = [part["steps"] for part
                         in self.chat(chat_id)["messages"][1::2]]
        self.assertEqual(steps, [[{"kind": "tool", "text": "Bash: 1"}],
                                 [{"kind": "tool", "text": "Bash: 2"}]])
        self.assertEqual(peep.call_count, 1)

    def test_a_step_that_is_written_after_the_stop(self) -> None:
        self.opens_session = False
        chat_id = self.start("a")
        step = PeepEntry("tool", "Bash: late", agent_requests.now_iso())
        chats.stop(self.context, ANN, chat_id)
        self.assertEqual(self.last(chat_id)["steps"], [])
        FakeAgent.sessions[self.calls[0][1]] = [step]
        self.assertEqual(self.last(chat_id)["steps"],
                         [{"kind": "tool", "text": "Bash: late"}])

    def test_the_last_steps_are_kept(self) -> None:
        chat_id = self.start("a")
        for number in range(150):
            self.log(self.calls[0][1], "tool", f"Read: {number}")
        steps = self.last(chat_id)["steps"]
        self.assertEqual(len(steps), 100)
        self.assertEqual(steps[-1]["text"], "Read: 149")

    def test_only_the_result_is_removed(self) -> None:
        note, tool = PeepEntry("text", "I look."), PeepEntry("tool", "Bash: x")
        answer = "It is slow. " * 50
        shown = PeepEntry("text", answer[:300].rstrip() + " …")
        refused = PeepEntry("text", "API Error: 529")
        for steps, values, expected in (
                ([note, tool, shown], {"response": answer}, [note, tool]),
                ([tool, note], {}, [tool, note]),
                ([tool, refused], {"error": "CLI exited 1: API Error: 529"},
                 [tool])):
            message = agent_requests.AgentRequest(**{
                "id": "", "owner": "", "message": "", "provider": "",
                "model": "", "session_id": "", "resume": False, "status": "",
                "response": "", "error": "", "job_id": None, **values})
            self.assertEqual(chats._without_result(steps, message), expected)


class DatabaseTest(ChatCase):
    def test_chats_stay_and_other_messages_go(self) -> None:
        chat_id = self.ask("keep")
        old = agent_requests.submit(self.context, ANN, "x", "codex")
        self.worker.tick()
        self.finish()
        two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
        self.execute("UPDATE agent_requests SET created_at = ?",
                     two_days_ago.isoformat())
        agent_requests.submit(self.context, ANN, "y", "codex")
        self.assertIsNone(agent_requests.get(self.context, old))
        self.assertEqual(self.last(chat_id)["text"], "answer 1")

    def test_an_old_database_opened_by_two_processes(self) -> None:
        for number in range(20):
            folder = self.root / str(number)
            folder.mkdir()
            context = CodeeMainContext(data_dir=folder)
            with closing(get_db_connection(context)) as conn, conn:
                conn.execute(
                    "CREATE TABLE agent_requests (id TEXT PRIMARY KEY,"
                    " owner TEXT NOT NULL, message TEXT NOT NULL,"
                    " provider TEXT NOT NULL, model TEXT NOT NULL,"
                    " session_id TEXT NOT NULL, resume INTEGER NOT NULL,"
                    " status TEXT NOT NULL, response TEXT NOT NULL DEFAULT '',"
                    " error TEXT NOT NULL DEFAULT '', job_id INTEGER,"
                    " created_at TEXT NOT NULL,"
                    " source TEXT NOT NULL DEFAULT 'mcp')")
                conn.execute(
                    "INSERT INTO agent_requests VALUES ('old', 'ann', 'hi',"
                    " 'codex', '', 's', 0, 'queued', '', '', NULL, '',"
                    " 'voice')")
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(agent_requests.init, [context] * 4))
            old = agent_requests.get(context, "old")
            self.assertEqual((old.source, old.chat_id, old.files,
                              old.started_at, old.finished_at),
                             ("voice", "", "[]", "", ""))
            chat_id = chats.send(context, ANN, "hi")
            with closing(get_db_connection(context)) as conn:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO agent_requests (id, owner, message,"
                        " provider, model, session_id, resume, status,"
                        " created_at, chat_id) VALUES ('x', '', '', '', '',"
                        " 'other', 0, 'queued', '', ?)", (chat_id,))


if __name__ == "__main__":
    unittest.main()
