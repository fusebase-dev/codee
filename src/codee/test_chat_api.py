import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.testclient import TestClient

from codee import admin_api, chat_api
from codee.lib import agent_requests, chats
from codee.lib.runtime_control import set_paused
from codee_main_context.context import CodeeMainContext

OWN = {"Origin": "http://testserver"}
ANN = {**OWN, "X-Forwarded-Email": "Ann@Example.com"}
BOB = {**OWN, "X-Forwarded-Email": "bob@example.com"}


class ChatApiTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.context = CodeeMainContext(data_dir=Path(directory.name))
        patcher = patch.dict("os.environ", CODEE_ADMIN_BASE_URL="",
                             CODEE_PROJECT_ROOT=directory.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        agent_requests.init(self.context)
        self.client = TestClient(
            Starlette(routes=chat_api.routes(self.context)))

    def post(self, headers=ANN, **fields):
        # With (None, value), httpx sends a multipart form, as the page does.
        return self.client.post(
            chat_api.MESSAGES_PATH, headers=headers,
            files={name: (None, value) for name, value in fields.items()})

    def refused(self, response, status: int, text: str) -> None:
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json(), {"error": text})

    def test_a_message_starts_a_chat_of_the_signed_in_user(self) -> None:
        response = self.post(text="Hello\r\nCodee", chat="", model="opus")

        self.assertEqual(response.status_code, 200)
        [message] = agent_requests.chat_messages(
            self.context, response.json()["chat"])
        self.assertEqual(
            (message.owner, message.message, message.model, message.status),
            ("ann@example.com", "Hello\nCodee", "opus", agent_requests.QUEUED))

    def test_the_next_message_goes_to_the_same_chat(self) -> None:
        chat = self.post(text="One").json()["chat"]
        self.refused(self.post(text="Two", chat=chat), 409, chats.STILL_OPEN)
        chats.stop(self.context, "ann@example.com", chat)

        self.assertEqual(self.post(text="Two", chat=chat).json(),
                         {"chat": chat})
        self.assertEqual(
            [message.message for message in agent_requests.chat_messages(
                self.context, chat)], ["One", "Two"])

    def test_with_no_sign_in_the_user_is_local(self) -> None:
        chat = self.post(OWN, text="Hello").json()["chat"]

        self.assertEqual(
            chats.get_chat(self.context, "local", chat)["owner"], "local")

    def test_another_site_cannot_send(self) -> None:
        for origin in ("https://evil.example", "http://testserver:3000",
                       "null", None):
            headers = {**ANN, "Origin": origin} if origin else {
                "X-Forwarded-Email": "ann@example.com"}
            with self.subTest(origin=origin):
                self.refused(self.post(headers, text="Hello"), 403,
                             "Cross-site request.")
        self.assertEqual(chats.list_chats(self.context, "ann@example.com"), [])

    def test_the_reason_of_a_refused_message(self) -> None:
        self.refused(self.post(text=" "), 400,
                     "Write a message or attach a file.")
        self.refused(self.post(text="Hello", chat="unknown"), 400,
                     "This chat does not exist")
        # The second text is too large for the form parser.
        for size in (chats.MAX_TEXT + 1, 2 * 1024 * 1024):
            self.refused(self.post(text="x" * size), 400, chats.TOO_LONG)
        chat = self.post(text="Hello").json()["chat"]
        self.assertEqual(self.post(BOB, text="Hi", chat=chat).status_code, 403)
        set_paused(self.context, True)
        self.refused(self.post(text="Hello"), 409, chats.PAUSED)

    def test_line_breaks_count_as_one_character(self) -> None:
        text = "\r\n" * (chats.MAX_TEXT - 1) + "x"

        self.assertEqual(self.post(text=text).status_code, 200)

    def test_the_admin_ui_has_the_route(self) -> None:
        response = TestClient(admin_api.api_app).post(chat_api.MESSAGES_PATH)

        self.refused(response, 403, "Cross-site request.")
