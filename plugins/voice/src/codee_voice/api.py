"""Routes of the side panel, under ``/voice/api``.

Every route needs the signed-in Codee user. A link is the random id one
browser makes for itself; it belongs to the first user who uses it.
"""
import re
from pathlib import Path
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from codee.lib import agent_requests
from codee.lib.runtime_control import is_paused
from codee_main_context.context import load_settings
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
BROWSER_SCRIPT = Path(__file__).parent / "skills" / "codee-browser" / "browser.py"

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


def message_text(user_text: str, link: str) -> str:
    return (PREAMBLE.format(script=BROWSER_SCRIPT, link=link)
            + "\n\n" + user_text)


def routes(store: Store, host: PluginHost) -> list[Route]:
    context = host.context

    def endpoint(handler):
        async def handle(request: Request):
            try:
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
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Refused(400, "Send the message as JSON.")
        text, session_id = body.get("text"), body.get("session_id") or ""
        if (not isinstance(text, str) or not text.strip()
                or len(text) > MAX_TEXT or "\0" in text):
            raise Refused(400, f"The message must be 1 to {MAX_TEXT} "
                               "characters.")
        if not isinstance(session_id, str):
            raise Refused(400, "session_id must be text.")
        link = await run_in_threadpool(check_link, body.get("link"), user)
        if is_paused(context):
            raise Refused(409, "Codee is paused. Try again later.")
        provider = model = ""
        if not session_id:
            settings = host.settings()
            # Pinned now, so the conversation survives a change of the default.
            provider = settings.get("agent", "").strip()
            if provider in ("", DEFAULT_AGENT):
                provider = load_settings(context.data_dir).coding_agent.value
            model = settings.get("model", "").strip()
        try:
            message_id = await run_in_threadpool(
                lambda: agent_requests.submit(
                    context, user, message_text(text, link), provider=provider,
                    model=model, session_id=session_id, source=SOURCE))
        except agent_requests.RequestError as exc:
            raise Refused(409, str(exc)) from None
        return JSONResponse({"message_id": message_id})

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
        if int(request.headers.get("content-length") or 0) > \
                speech.MAX_AUDIO + 64 * 1024:
            raise Refused(400, "The recording is longer than 25 MB.")
        try:
            form = await request.form(max_files=1)
        except Exception:
            raise Refused(400, "Send the recording as multipart field audio.") \
                from None
        upload = form.get("audio")
        if not hasattr(upload, "read"):
            raise Refused(400, "Send the recording as multipart field audio.")
        content_type = upload.content_type or ""
        if not content_type.startswith(("audio/webm", "audio/ogg",
                                        "video/webm")):
            raise Refused(400, "Send the recording as webm or ogg.")
        audio = await upload.read()
        if not audio:
            return JSONResponse({"text": ""})
        if len(audio) > speech.MAX_AUDIO:
            raise Refused(400, "The recording is longer than 25 MB.")
        key, model = openai_settings("stt_model")
        text = await run_in_threadpool(speech.transcribe, key, model, audio,
                                       content_type)
        return JSONResponse({"text": text})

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

    return [
        Route(PREFIX + "/transcribe", endpoint(transcribe), methods=["POST"]),
        Route(PREFIX + "/speech", endpoint(speak), methods=["POST"]),
        Route(PREFIX + "/status", endpoint(status), methods=["GET"]),
        Route(PREFIX + "/messages", endpoint(send), methods=["POST"]),
        Route(PREFIX + "/messages/{id}", endpoint(read), methods=["GET"]),
        Route(PREFIX + "/messages/{id}/cancel", endpoint(cancel),
              methods=["POST"]),
    ]
