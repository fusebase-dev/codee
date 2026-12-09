"""Routes of the side panel, under ``/voice/api``.

Every route needs the signed-in Codee user. A link is the random id one
browser makes for itself; it belongs to the first user who uses it.
"""
import asyncio
import base64
import binascii
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from codee.lib import agent_requests
from codee.lib.runtime_control import is_paused
from codee_main_context.context import load_settings, skills_dir
from codee_plugin_abstract.plugin import PluginHost

from codee_voice import speech
from codee_voice.plugin import DEFAULT_AGENT, VoicePlugin
from codee_voice.store import Store

PREFIX = "/voice/api"
SOURCE = "voice"
USER_HEADER = "X-Forwarded-Email"
LOOPBACK = ("localhost", "127.0.0.1", "::1")
LOCAL_USER = "local"
MAX_TEXT = 8000
_LINK = re.compile(r"[A-Za-z0-9_-]{16,64}")
# The long poll answers before oauth2-proxy stops a request (30 seconds).
POLL_SECONDS = 25
MAX_RESULT = 20 * 1024 * 1024
MAX_VIDEO = 300 * 1024 * 1024
MAX_EVENTS = 5 * 1024 * 1024
_LANGUAGE = re.compile(r"[a-z]{2}")
TOO_LARGE = "The recording is larger than 300 MB. Record a shorter part."
MAX_FILES = 5
MAX_FILE = 20 * 1024 * 1024
FILES_TOO_LARGE = (f"Attach up to {MAX_FILES} files of up to "
                   f"{MAX_FILE // 1024 // 1024} MB each.")
UPDATE = ("Update the Codee extension: download it again on the Voice card "
          "and reload it.")

PREAMBLE = (
    "Codee voice panel. The user talks to you from the Codee side panel in "
    "Chrome, about the page in their active tab. Your answer is read aloud in "
    "full, so write it for listening: short plain sentences in the language "
    "of the user, no tables, code blocks, markdown marks or raw links unless "
    "the user asks for them. When you change files or have long output, say "
    "in one or two sentences what you did and where it is.\n"
    "To look at the page or mark parts of it, use the codee-browser skill: "
    "python3 {script} --link {link} followed by a command.")


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def signed_in_user(request: Request, host: PluginHost) -> str:
    """The sign-in proxy's user, as the MCP plugin finds it."""
    if name := request.headers.get(USER_HEADER, "").strip().lower():
        return name
    if urlsplit(host.base_url()).hostname in LOOPBACK:
        return LOCAL_USER
    raise Refused(401, "Sign in to Codee")


def check_origin(request: Request, host: PluginHost) -> None:
    """Refuse a POST from another site: it gets the sign-in cookie too."""
    origin = request.headers.get("origin", "")
    admin = urlsplit(host.base_url())
    if (not origin.startswith("chrome-extension://")
            and origin != f"{admin.scheme}://{admin.netloc}"):
        raise Refused(403, "Cross-site request.")


def browser_script():
    # The link Codee makes in the project: from it the CLI finds browser.db.
    return skills_dir() / "codee-browser" / "browser.py"


def message_text(user_text: str, link: str, voice_prompt: str = "") -> str:
    parts = [PREAMBLE.format(script=browser_script(), link=link),
             voice_prompt.strip(), user_text]
    return "\n\n".join(part for part in parts if part)


def recording_text(video: Path, events: Path, duration_ms,
                   language: str) -> str:
    """The user text of a recording: where it is and how to read it."""
    if not isinstance(duration_ms, (int, float)) or duration_ms < 0:
        duration_ms = 0
    minutes, seconds = divmod(round(duration_ms / 1000), 60)
    size = video.stat().st_size / 1024 / 1024
    lines = ["The user sent a screen recording (a Chrome tab, window or "
             "screen: see capture in events.json) with their voice. "
             "Their request is in what they say.",
             f"Video: {video} ({minutes}:{seconds:02d}, {size:.1f} MB)",
             f"Events: {events}"]
    if language:
        lines.append(f"Speech language: {language}. Transcribe with this "
                     "language set (language parameter), do not detect it.")
    lines.append("Transcribe the video audio, read events.json, take frames "
                 "at the times you need with ffmpeg. How: the codee-browser "
                 "skill, section Recordings.")
    return "\n".join(lines)


def routes(store: Store, host: PluginHost) -> list[Route]:
    context = host.context

    def endpoint(handler):
        async def handle(request: Request):
            try:
                if request.method != "GET":
                    check_origin(request, host)
                user = signed_in_user(request, host)
                return await handler(request, user)
            except (Refused, speech.SpeechError) as exc:
                return _error(exc.status, str(exc))
        return handle

    def check_link(link, user: str) -> str:
        if not isinstance(link, str) or not _LINK.fullmatch(link):
            raise Refused(400, "The extension sent no valid link id.")
        if not store.claim_link(link, user):
            raise Refused(403, "This browser is linked to another Codee user")
        return link

    async def own_request(request: Request, user: str):
        found = await run_in_threadpool(
            agent_requests.get, context, request.path_params["id"])
        if found is None or found.owner != user or found.source != SOURCE:
            raise Refused(404, "No such message.")
        return found

    async def status(request: Request, user: str):
        await run_in_threadpool(check_link, request.query_params.get("link"),
                                user)
        return JSONResponse({"user": user})

    async def send(request: Request, user: str):
        # JSON, or a multipart form when the user attached files (NIM-49837).
        files = []
        if request.headers.get("content-type", "").startswith("multipart/"):
            # No Content-Length = no size limit before the body is on disk.
            if "content-length" not in request.headers:
                raise Refused(411, "Send the files with a Content-Length.")
            if int(request.headers["content-length"]) > \
                    MAX_FILES * MAX_FILE + MAX_TEXT * 4 + 64 * 1024:
                raise Refused(413, FILES_TOO_LARGE)
            try:
                body = await request.form(max_files=MAX_FILES, max_fields=5)
            except Exception:
                raise Refused(400, FILES_TOO_LARGE) from None
            files = body.getlist("files")
            if (not all(hasattr(file, "read") for file in files)
                    or any(file.size > MAX_FILE for file in files)):
                raise Refused(413, FILES_TOO_LARGE)
        else:
            try:
                body = await request.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                raise Refused(400, "Send the message as JSON.")
        text, session_id = body.get("text") or "", body.get("session_id") or ""
        if (not isinstance(text, str) or not (text.strip() or files)
                or len(text) > MAX_TEXT or "\0" in text):
            raise Refused(400, f"The message must be 1 to {MAX_TEXT} "
                               "characters.")
        if not isinstance(session_id, str):
            raise Refused(400, "session_id must be text.")
        link = await run_in_threadpool(check_link, body.get("link"), user)
        check_paused()
        folder = None
        if files:
            folder, lines = await run_in_threadpool(save_files, files)
            text = "\n".join([text, *lines]).strip()
        try:
            message_id = await submit(user, link, session_id, text)
        except Refused:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
            raise
        return JSONResponse({"message_id": message_id})

    def save_files(files) -> tuple[Path, list[str]]:
        """Save the attached files in a new folder; the lines for the agent."""
        folder = store.new_recording()
        lines = ["The user attached files to this message. Read them:"]
        for number, file in enumerate(files, 1):
            # Only the last part of the name: it cannot leave the folder.
            name = re.sub(r"[^\w. -]", "_", Path(file.filename or "").name)
            name = name.strip(". ") or "file"
            path = folder / f"{number}-{name}"
            with path.open("wb") as out:
                file.file.seek(0)
                shutil.copyfileobj(file.file, out, 1024 * 1024)
            lines.append(f"- {path} ({file.content_type or 'unknown type'}, "
                         f"{file.size / 1024:.0f} KB)")
        return folder, lines

    async def recording(request: Request, user: str):
        if "content-length" not in request.headers:
            raise Refused(411, "Send the recording with a Content-Length.")
        if int(request.headers["content-length"]) > \
                MAX_VIDEO + MAX_EVENTS + 64 * 1024:
            raise Refused(413, TOO_LARGE)
        try:
            form = await request.form(max_files=2, max_fields=5)
        except Exception:
            raise Refused(400, "Send the recording as a multipart form.") \
                from None
        video, events = form.get("video"), form.get("events")
        language = form.get("language") or ""
        session_id = form.get("session_id") or ""
        if not hasattr(video, "read") or not (video.content_type or "") \
                .startswith("video/webm"):
            raise Refused(400, "Send the video as a webm file in field video.")
        if not video.size:
            raise Refused(400, "The video is empty.")
        if video.size > MAX_VIDEO:
            raise Refused(413, TOO_LARGE)
        if not hasattr(events, "read") or events.size > MAX_EVENTS:
            raise Refused(400, "Send events.json as a file of up to 5 MB in "
                               "field events.")
        raw = await events.read()
        try:
            log = json.loads(raw)
        except ValueError:
            log = None
        if not isinstance(log, dict):
            raise Refused(400, "events.json is not a JSON object.")
        if not isinstance(language, str) or (
                language and not _LANGUAGE.fullmatch(language)):
            raise Refused(400, "The speech language must be empty or two "
                               "lowercase letters, for example en.")
        if not isinstance(session_id, str):
            raise Refused(400, "session_id must be text.")
        link = await run_in_threadpool(check_link, form.get("link"), user)
        check_paused()

        def save() -> tuple[Path, Path]:
            folder = store.new_recording()
            with (folder / "recording.webm").open("wb") as out:
                video.file.seek(0)
                shutil.copyfileobj(video.file, out, 1024 * 1024)
            (folder / "events.json").write_bytes(raw)
            return folder / "recording.webm", folder / "events.json"
        video_path, events_path = await run_in_threadpool(save)
        text = recording_text(video_path, events_path,
                              log.get("duration_ms"), language)
        try:
            message_id = await submit(user, link, session_id, text)
        except Refused:
            shutil.rmtree(video_path.parent, ignore_errors=True)
            raise
        return JSONResponse({"message_id": message_id})

    def check_paused() -> None:
        if is_paused(context):
            raise Refused(409, "Codee is paused. Try again later.")

    async def submit(user: str, link: str, session_id: str, text: str) -> str:
        """Queue one agent turn of the panel conversation; the message id."""
        provider = model = ""
        # Read on each message: a changed prompt applies to an open chat too.
        settings = host.settings()
        if not session_id:
            # Pinned now, so the conversation survives a change of the default.
            provider = settings.get("agent", "").strip()
            if provider in ("", DEFAULT_AGENT):
                provider = load_settings(context.data_dir).coding_agent.value
            model = settings.get("model", "").strip()
        message = message_text(text, link, settings.get("voice_prompt", ""))
        try:
            return await run_in_threadpool(
                lambda: agent_requests.submit(
                    context, user, message, provider=provider, model=model,
                    session_id=session_id, source=SOURCE))
        except agent_requests.RequestError as exc:
            raise Refused(409, str(exc)) from None

    async def read(request: Request, user: str):
        found = await own_request(request, user)
        return JSONResponse({"status": found.status, "answer": found.response,
                             "error": found.error,
                             "session_id": found.session_id})

    async def cancel(request: Request, user: str):
        found = await own_request(request, user)
        cancelled = await run_in_threadpool(agent_requests.cancel, context,
                                            found.id)
        return JSONResponse({"cancelled": cancelled})

    def openai_settings(model_field: str) -> tuple[str, str]:
        settings = host.settings()
        field = next(f for f in VoicePlugin.SETTINGS_FIELDS
                     if f.key == model_field)
        return (settings.get("openai_api_key", "").strip(),
                settings.get(model_field, "").strip() or field.default)

    async def transcribe(request: Request, user: str):
        # Old extensions send speech here; now the agent transcribes it.
        raise Refused(410, UPDATE)

    async def speak(request: Request, user: str):
        try:
            body = await request.json()
        except ValueError:
            body = None
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or len(text) > speech.MAX_SPEECH:
            raise Refused(400, f"The text must be 1 to {speech.MAX_SPEECH} "
                               "characters.")
        text = speech.plain_text(text)
        if not text:
            raise Refused(400, "The text has no words to read.")
        key, model = openai_settings("tts_model")
        audio = await run_in_threadpool(speech.speech, key, model, text)
        return StreamingResponse(audio, media_type="audio/mpeg")

    async def next_command(request: Request, user: str):
        link = await run_in_threadpool(check_link,
                                       request.query_params.get("link"), user)
        await run_in_threadpool(store.cleanup)
        deadline = asyncio.get_running_loop().time() + POLL_SECONDS
        while not await request.is_disconnected():
            command = await run_in_threadpool(store.claim_command, link)
            if command or asyncio.get_running_loop().time() >= deadline:
                return JSONResponse({"command": command})
            await asyncio.sleep(0.2)
        return JSONResponse({"command": None})

    async def command_result(request: Request, user: str):
        command_id = request.path_params["id"]
        owner = await run_in_threadpool(store.command_owner, command_id)
        if owner is None:
            raise Refused(404, "No such command.")
        if owner != user:
            raise Refused(403, "This command belongs to another Codee user")
        if int(request.headers.get("content-length") or 0) > MAX_RESULT:
            raise Refused(400, "The result is larger than 20 MB.")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Refused(400, "Send the result as JSON.")
        error = body.get("error") or ""
        result = body.get("result")
        if not isinstance(error, str):
            raise Refused(400, "error must be text.")
        if not error and isinstance(result, dict) and "png" in result:
            try:
                png = base64.b64decode(result.pop("png"), validate=True)
            except (binascii.Error, TypeError, ValueError):
                raise Refused(400, "The screenshot is not base64.") from None
            path = await run_in_threadpool(store.save_shot, command_id, png)
            result["path"] = str(path)
        if not await run_in_threadpool(store.finish, command_id, result,
                                       error):
            raise Refused(409, "Codee stopped waiting for this command.")
        return JSONResponse({"ok": True})

    return [
        Route(PREFIX + "/commands", endpoint(next_command), methods=["GET"]),
        Route(PREFIX + "/commands/{id:int}/result", endpoint(command_result),
              methods=["POST"]),
        Route(PREFIX + "/transcribe", endpoint(transcribe), methods=["POST"]),
        Route(PREFIX + "/recordings", endpoint(recording), methods=["POST"]),
        Route(PREFIX + "/speech", endpoint(speak), methods=["POST"]),
        Route(PREFIX + "/status", endpoint(status), methods=["GET"]),
        Route(PREFIX + "/messages", endpoint(send), methods=["POST"]),
        Route(PREFIX + "/messages/{id}", endpoint(read), methods=["GET"]),
        Route(PREFIX + "/messages/{id}/cancel", endpoint(cancel),
              methods=["POST"]),
    ]
