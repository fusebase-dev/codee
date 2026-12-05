"""Speech to text and text to speech with OpenAI.

The key comes from the plugin settings on each call. It goes only into the
request to OpenAI: never into an answer or a log line.
"""
import logging
import re

import requests

log = logging.getLogger(__name__)

OPENAI = "https://api.openai.com/v1"
TIMEOUT = 60
VOICE = "alloy"  # Works with all OpenAI speech models.
MAX_AUDIO = 25 * 1024 * 1024  # OpenAI limit for transcriptions.
MAX_SPEECH = 4000
PROMPT = "Codee, FuseBase, Jira."

NO_KEY = "Set the OpenAI key on the Voice plugin card in Codee."
BAD_KEY = "The OpenAI key on the Voice plugin card is not valid."
BUSY = "OpenAI is busy or out of credit. Try again in a minute."
OFFLINE = "Codee could not reach OpenAI. Try again."
FAILED = "OpenAI could not do this request. Try again."


class SpeechError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


_MARKDOWN = [
    (re.compile(r"!?\[([^\]]*)\]\([^)]*\)"), r"\1"),     # [text](url)
    (re.compile(r"https?://\S+"), "link"),
    (re.compile(r"^[ \t]*```.*$", re.M), ""),               # code fences
    (re.compile(r"^[ \t]{0,3}#{1,6}\s+", re.M), ""),         # headings
    (re.compile(r"^[ \t]{0,3}> ?", re.M), ""),              # quotes
    (re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])\s+", re.M), ""),  # list marks
    (re.compile(r"(\*{1,3})(\S(?:.*?\S)?)\1"), r"\2"),  # bold, italics
    (re.compile(r"(?<!\w)(_{1,3})(\S(?:.*?\S)?)\1(?!\w)"), r"\2"),
    (re.compile(r"`+"), ""),
]


def plain_text(markdown: str) -> str:
    """The words of a markdown text, as they must be spoken."""
    for pattern, replacement in _MARKDOWN:
        markdown = pattern.sub(replacement, markdown)
    return markdown.strip()


def _post(path: str, key: str, **kwargs) -> requests.Response:
    if not key:
        raise SpeechError(400, NO_KEY)
    try:
        response = requests.post(f"{OPENAI}{path}", timeout=TIMEOUT,
                                 headers={"Authorization": f"Bearer {key}"},
                                 **kwargs)
    except requests.RequestException as exc:
        log.warning("OpenAI %s failed: %s", path, type(exc).__name__)
        raise SpeechError(502, OFFLINE) from None
    if response.ok:
        return response
    log.warning("OpenAI %s answered %s", path, response.status_code)
    response.close()
    if response.status_code == 401:
        raise SpeechError(502, BAD_KEY)
    if response.status_code == 429:
        raise SpeechError(502, BUSY)
    raise SpeechError(502, FAILED)


def transcribe(key: str, model: str, audio: bytes, content_type: str) -> str:
    extension = "ogg" if "ogg" in content_type else "webm"
    response = _post(
        "/audio/transcriptions", key,
        data={"model": model, "prompt": PROMPT, "response_format": "json"},
        files={"file": (f"speech.{extension}", audio, content_type)})
    try:
        return (response.json().get("text") or "").strip()
    except ValueError:
        raise SpeechError(502, FAILED) from None


def speech(key: str, model: str, text: str):
    """mp3 bytes of the text, in parts as OpenAI sends them."""
    response = _post("/audio/speech", key, stream=True,
                     json={"model": model, "voice": VOICE, "input": text,
                           "response_format": "mp3"})

    def chunks():
        with response:
            yield from response.iter_content(64 * 1024)
    return chunks()
