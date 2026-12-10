"""The route that takes a chat message from the admin UI.

It is not a Reflex event, because an event gives no answer to the component.
With the answer, a refused message stays in the input.
"""
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from codee.lib import chats
from codee.lib.web_access import LOCAL_USER, is_own_origin, signed_in_user
from codee_main_context.context import CodeeMainContext

MESSAGES_PATH = "/chat/api/messages"


def routes(context: CodeeMainContext) -> list[Route]:
    async def send(request: Request) -> JSONResponse:
        # Another site can send a form here with the sign-in of the user.
        if not is_own_origin(request.headers.get("origin"),
                             request.headers.get("host", "")):
            return _error(403, "Cross-site request.")
        try:
            form = await request.form(max_files=0, max_fields=3)
        except HTTPException:
            # The page sends a correct form, so a field is larger than 1 MB.
            return _error(400, chats.TOO_LONG)
        user = signed_in_user(request.headers) or LOCAL_USER
        # A browser sends each line break of a form as CRLF.
        text = form.get("text", "").replace("\r\n", "\n")
        try:
            chat_id = await run_in_threadpool(
                chats.send, context, user, text, form.get("chat", ""),
                form.get("model", ""))
        except chats.ChatError as exc:
            return _error(exc.status, str(exc))
        return JSONResponse({"chat": chat_id})

    return [Route(MESSAGES_PATH, send, methods=["POST"])]


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)
