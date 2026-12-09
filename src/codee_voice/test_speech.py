import logging
import unittest
from unittest import mock

import requests

from codee_voice import speech
from codee_voice.api import UPDATE
from codee_voice.test_voice import ANN, Case

KEY = "sk-secret-0123456789"


def openai(status=200, json=None, chunks=(b"ID3", b"mp3")):
    response = mock.Mock(ok=status < 400, status_code=status)
    response.json.return_value = json or {}
    response.iter_content.return_value = iter(chunks)
    response.__enter__ = lambda self: self
    response.__exit__ = lambda self, *exc: None
    return response


class SpeechTest(Case):
    def setUp(self) -> None:
        super().setUp()
        self.settings = {"openai_api_key": KEY}
        patcher = mock.patch("codee_voice.speech.requests.post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)

    def speak(self, text):
        return self.http.post("/voice/api/speech", headers=ANN,
                              json={"text": text})

    def test_transcribe_is_gone(self) -> None:
        response = self.http.post("/voice/api/transcribe", headers=ANN,
                                  files={"audio": ("a.webm", b"x",
                                                   "audio/webm")})
        self.assertEqual((response.status_code, response.json()),
                         (410, {"error": UPDATE}))
        self.post.assert_not_called()

    def test_speech_streams_mp3_of_plain_text(self) -> None:
        self.post.return_value = openai()
        response = self.speak("**Save** is `disabled`, see [docs](https://x.io)")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "audio/mpeg")
        self.assertEqual(response.content, b"ID3mp3")
        kwargs = self.post.call_args.kwargs
        self.assertEqual(kwargs["json"], {
            "model": "gpt-4o-mini-tts", "voice": "alloy",
            "input": "Save is disabled, see docs", "response_format": "mp3"})
        self.assertTrue(kwargs["stream"])

    def test_model_settings(self) -> None:
        self.settings.update(tts_model="tts-1")
        self.post.return_value = openai()
        self.speak("a")
        self.assertEqual(self.post.call_args.kwargs["json"]["model"], "tts-1")

    def test_speech_bad_input(self) -> None:
        for body in ({"text": ""}, {"text": "x" * 4001}, {"text": 5}, [],
                     {"text": "**`` ``**"}):
            response = self.http.post("/voice/api/speech", headers=ANN,
                                      json=body)
            self.assertEqual(response.status_code, 400, body)
        self.post.assert_not_called()
        self.post.return_value = openai()
        self.assertEqual(self.speak("x" * 4000).status_code, 200)

    def test_errors_are_plain_sentences_without_the_key(self) -> None:
        cases = [
            (openai(401), 502, speech.BAD_KEY),
            (openai(429), 502, speech.BUSY),
            (openai(500), 502, speech.FAILED),
            (requests.Timeout("t " + KEY), 502, speech.OFFLINE),
            (requests.ConnectionError("c " + KEY), 502, speech.OFFLINE),
        ]
        for outcome, status, message in cases:
            if isinstance(outcome, Exception):
                self.post.side_effect, self.post.return_value = outcome, None
            else:
                self.post.side_effect, self.post.return_value = None, outcome
            with self.assertLogs("codee_voice.speech", logging.WARNING) as logs:
                response = self.speak("hi")
            self.assertEqual((response.status_code, response.json()),
                             (status, {"error": message}))
            self.assertNotIn(KEY, response.text)
            self.assertNotIn(KEY, "\n".join(logs.output))

    def test_no_key(self) -> None:
        self.settings = {}
        response = self.speak("hi")
        self.assertEqual((response.status_code, response.json()),
                         (400, {"error": speech.NO_KEY}))
        self.post.assert_not_called()
        # The chat routes do not need the key.
        status = self.http.get("/voice/api/status",
                               params={"link": "link-ann-0123456789abcdef"},
                               headers=ANN)
        self.assertEqual(status.status_code, 200)


class PlainTextTest(unittest.TestCase):
    def test_marks_are_removed(self) -> None:
        cases = {
            "## Result\n\n- **Bold** and *italic* and __under__\n"
            "1. `code` here": "Result\n\nBold and italic and under\ncode here",
            "Open [the settings](https://a.b/c) or https://x.io/y?z=1.":
                "Open the settings or link",
            "```js\nlet a = 1;\n```": "let a = 1;",
            "> quote ***both***": "quote both",
            "keep snake_case_name and 2 * 3 * 4": "keep snake_case_name and "
                                                  "2 * 3 * 4",
        }
        for markdown, spoken in cases.items():
            self.assertEqual(speech.plain_text(markdown), spoken, markdown)
