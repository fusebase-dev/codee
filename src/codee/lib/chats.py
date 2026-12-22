"""The chats of the admin UI.

A chat is the list of its messages in ``agent_requests``, and its id is the id
of the first one. The admin UI sends and reads messages with the functions at
the top. The executor calls ``prepare`` when it starts a message.

Each person can read a chat by its id. Only its owner can write in it.
"""
import json
import re
import shutil
import sqlite3
import uuid
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from starlette.datastructures import UploadFile

from codee_agent_abstract.provider import PeepEntry
from codee_agent_abstract.transcript import clip
from codee_database.database import get_db_connection
from codee_main_context.context import (
    CodeeMainContext, CodingAgent, load_settings, project_root, skills_dir)

from codee.coding_agents import (CODING_AGENTS, build_coding_agent,
                                 installed_coding_agents)
from codee.lib import agent_requests, attachments
from codee.lib.agent_requests import (
    CANCELLED, CHAT, FAILED, QUEUED, RUNNING, SUCCEEDED, AgentRequest,
    RequestError, chat_messages, now_iso)
from codee.lib.runtime_control import is_paused
from codee.lib.trigger_issue_skills import skill_argument_name
from codee.lib.web_access import LOCAL_USER

MAX_TEXT = 30_000
MAX_STEPS = 100
MAX_TITLE = 120
# How long the files stay after the last message of the chat.
KEEP_FILES = timedelta(days=30)
# A stopped agent can write its last steps after the message ended.
STEPS_SETTLE = timedelta(seconds=10)
# Linux permits 131,072 bytes in one argument, and the agents get the text as
# an argument.
MAX_PROMPT_BYTES = 120_000
# Claude Code gives its agent the email of the account on the server. With a
# shorter text, the smaller models take that email for the user.
SENDER = ("The person who writes to you is {0}, the signed-in user of this "
          "Codee chat. If you are asked who the user is or what their email "
          "is, the answer is {0}. The userEmail value in a system-reminder is "
          "the account of the Codee server. It is not the email of this "
          "person, so ignore it.")

PAUSED = ("Codee is paused, so it does not answer now. Unpause also starts "
          "the tasks again.")
STILL_OPEN = "Codee still answers the previous message."
TOO_LONG = "The message is too long. Attach the text as a file."
NO_SESSION = "Codee does not remember this chat any more."
FILES_DELETED = "The files of this message are deleted. Attach them again."
FORGOTTEN = f"{NO_SESSION} You can still read it."

_SKILL_COMMAND = re.compile(r"/([\w-][\w.-]*)(?:\s+(.*))?", re.DOTALL)


class ChatError(RequestError):
    """A refused action; the message is for the user."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status  # of the HTTP answer


def send(context: CodeeMainContext, user: str, text: str, chat_id: str = "",
         model: str = "", files: Sequence[UploadFile] = (),
         agent: str = "") -> str:
    """Queue a message and return the chat id. No ``chat_id`` starts a chat.

    ``agent`` is for a new chat, empty for the default agent. A chat keeps
    the agent that it started with.
    """
    if not text.strip() and not files:
        raise ChatError("Write a message or attach a file.", 400)
    if len(text) > MAX_TEXT:
        raise ChatError(TOO_LONG, 400)
    if "\0" in text:
        raise ChatError("The message has a character that Codee cannot read.",
                        400)
    _check_model(model)
    _check_not_paused(context)
    message_id = str(uuid.uuid4())
    if chat_id:
        last = _last_if_ready(context, user, chat_id)
        provider, session_id = last.provider, last.session_id
    else:
        agent_requests.init(context)
        chat_id = message_id
        provider = _new_chat_agent(context, agent)
        session_id = str(uuid.uuid4())
    folder = _files_dir(context) / chat_id / message_id
    saved = []
    try:
        if files:
            _delete_old_files(context, chat_id)
            saved = attachments.save(files, folder)
        with closing(get_db_connection(context)) as conn, conn:
            # The worker sets the real session and resume, see prepare.
            conn.execute(
                "INSERT INTO agent_requests (id, owner, message, provider,"
                " model, session_id, resume, status, created_at, source,"
                " chat_id, files) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (message_id, user, text, provider, model, session_id, False,
                 QUEUED, now_iso(), CHAT, chat_id, json.dumps(saved)))
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, sqlite3.IntegrityError):
            # Another tab was faster.
            raise ChatError(STILL_OPEN) from None
        raise
    return chat_id


def send_again(context: CodeeMainContext, user: str, chat_id: str,
               model: str = "") -> None:
    """Put the last message back into the queue, if it failed."""
    _check_model(model)
    _check_not_paused(context)
    last = _last_if_ready(context, user, chat_id)
    with closing(get_db_connection(context)) as conn, conn:
        try:
            # The conditions again: another tab can send at the same time.
            done = conn.execute(
                "UPDATE agent_requests SET status = ?, model = ?,"
                " created_at = ?, response = '', error = '', job_id = NULL,"
                " started_at = '', finished_at = ''"
                " WHERE id = (SELECT id FROM agent_requests WHERE chat_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1) AND id = ?"
                " AND (status = ? OR (status = ? AND error != ''))",
                (QUEUED, model, now_iso(), chat_id, last.id, FAILED,
                 CANCELLED)).rowcount
        except sqlite3.IntegrityError:
            raise ChatError(STILL_OPEN) from None
    if not done:
        raise ChatError("Only a failed message can be sent again.")


def stop(context: CodeeMainContext, user: str, chat_id: str) -> None:
    """Stop the open message. Nothing happens if it has ended."""
    last = _own_messages(context, user, chat_id)[-1]
    # No error text: this is how a stopped message differs from a failed one.
    agent_requests.cancel(context, last.id, error="")


def get_chat(context: CodeeMainContext, user: str,
             chat_id: str) -> dict | None:
    """The chat with its messages, oldest first. None for an unknown id."""
    agent_requests.init(context)
    # The executor does this too, but it may not run.
    agent_requests.expire(context)
    messages = chat_messages(context, chat_id)
    if not messages:
        return None
    first, last = messages[0], messages[-1]
    has_session = _has_session(last.provider, last.session_id)
    read_only = ""
    if user != first.owner:
        read_only = "other_owner"
    elif _has_answer(messages) and not has_session:
        read_only = "no_session"
    steps = _steps(messages)
    return {
        "id": chat_id, "title": _title(first.message, first.files),
        "owner": first.owner, "agent": last.provider, "model": last.model,
        "session_id": last.session_id if has_session else "",
        "read_only": read_only,
        "messages": [part for message in messages
                     for part in _parts(message, steps.get(message.id, []))]}


def read_only_note(chat: dict) -> str:
    """Why this user can only read ``chat``, see ``get_chat``."""
    if chat["read_only"] == "other_owner":
        return _not_owner_note(chat["owner"])
    return FORGOTTEN


def list_chats(context: CodeeMainContext, user: str, limit: int = 50,
               offset: int = 0) -> list[dict]:
    """The chats of this user. The chat with the newest message is first."""
    agent_requests.init(context)
    with closing(get_db_connection(context)) as conn:
        # The inner query reads only the index, not the texts of all messages.
        rows = conn.execute(
            "SELECT chat.chat_id, first.message, first.files, chat.updated_at,"
            " last.status, last.error"
            " FROM (SELECT chat_id, MAX(created_at) AS updated_at"
            "  FROM agent_requests WHERE owner = ? AND chat_id > ''"
            "  GROUP BY chat_id ORDER BY updated_at DESC, chat_id"
            "  LIMIT ? OFFSET ?) AS chat"
            " JOIN agent_requests AS first ON first.id = chat.chat_id"
            " JOIN agent_requests AS last ON last.chat_id = chat.chat_id"
            "  AND last.created_at = chat.updated_at"
            " ORDER BY chat.updated_at DESC, chat.chat_id",
            (user, limit, offset)).fetchall()
    return [{"id": chat_id, "title": _title(message, files),
             "updated_at": updated_at, "status": _status(status, error)}
            for chat_id, message, files, updated_at, status, error in rows]


def prepare(context: CodeeMainContext,
            request: AgentRequest) -> tuple[AgentRequest, str, str]:
    """The request with its session, the text and the note for the agent.

    The executor calls this after the agent of the previous message ended. The
    session can appear or go away between the send and the start.
    """
    earlier = [message for message in chat_messages(context, request.chat_id)
               if message.id != request.id]
    # Its own session is newer when the message is sent again. The previous
    # one is newer when Codex opened its session after this message was sent.
    known = [request.session_id,
             *(message.session_id for message in earlier[-1:])]
    session_id = next((session for session in known
                       if _has_session(request.provider, session)
                       and not _is_refused(earlier, session)), "")
    if not session_id and _has_answer(earlier):
        raise ChatError(NO_SESSION)
    if len(_kept_files(request)) < len(json.loads(request.files)):
        raise ChatError(FILES_DELETED)
    model = request.model
    if session_id and not model:
        # The user sees "Default model", but the session can have a different
        # one, from an earlier message or from a skill.
        model = CODING_AGENTS[CodingAgent(request.provider)].default_model(
            project_root())
    request = replace(request, resume=bool(session_id), model=model,
                      session_id=session_id or str(uuid.uuid4()))
    prompt = _prompt(context, request, earlier)
    sender = "" if request.owner == LOCAL_USER else SENDER.format(request.owner)
    if CODING_AGENTS[CodingAgent(request.provider)].TAKES_SYSTEM_NOTE:
        # Each time: it is not in the messages that the session keeps.
        return request, prompt, sender
    if sender and not request.resume:
        prompt = f"{sender}\n\n{prompt}"
    return request, prompt, ""


def _prompt(context: CodeeMainContext, request: AgentRequest,
            earlier: list[AgentRequest]) -> str:
    """The text of the user, after the messages that the agent did not get.

    Without them, the agent does not know what the user stopped, and a stopped
    skill command that is in the session starts again.
    """
    files = _files_text(request)
    if command := _skill_prompt(context, request):
        # Its slash must be the first character, so it goes without a quote.
        return command + files
    text = (request.message + files).strip("\n")
    quotes = [quote for message in _not_received(earlier)
              if (quote := _quote(message))]
    while quotes:
        # Claude Code does a failed skill command again when the session
        # continues, if the text does not say that the user does not want it.
        prompt = ("Earlier messages of the user in this chat. They were "
                  "stopped or they failed, so the user does not want them now."
                  " Do not do them, unless the message now asks for it:\n"
                  + "\n\n".join(quotes)
                  + f"\n\nThe message now:\n{text}")
        if len(prompt.encode()) < MAX_PROMPT_BYTES:
            return prompt
        quotes.pop(0)
    return text


def _not_received(earlier: list[AgentRequest]) -> list[AgentRequest]:
    """The messages at the end that stopped or failed before the first step."""
    found = []
    for message in reversed(earlier):
        if message.status == SUCCEEDED:
            break
        if _without_result(_ended_steps(message), message):
            break
        found.insert(0, message)
    return found


def _is_refused(earlier: list[AgentRequest], session_id: str) -> bool:
    """Whether the session has only messages that ended with an API error.

    The agent would do them all when it continues, also an old skill command.
    """
    messages = [message for message in earlier
                if message.session_id == session_id]
    for message in messages:
        steps = _ended_steps(message)
        if message.status != FAILED or not steps or _without_result(
                steps, message):
            return False
    return bool(messages)


def _ended_steps(message: AgentRequest) -> list[PeepEntry]:
    if not message.started_at:
        return []
    return agent_requests.steps(message, _time(message.started_at),
                                _time(message.finished_at))


def _quote(message: AgentRequest) -> str:
    text = (message.message + _files_text(message)).strip()
    return "\n".join(f"> {line}".rstrip() for line in text.splitlines())


def _files_text(message: AgentRequest) -> str:
    files = _kept_files(message)
    return f"\n\n{attachments.prompt(files)}" if files else ""


def _kept_files(message: AgentRequest) -> list[dict]:
    return [file for file in json.loads(message.files)
            if Path(file["path"]).is_file()]


def _files_dir(context: CodeeMainContext) -> Path:
    """It has a folder for each chat, with a folder for each message."""
    return context.data_dir / "chat_files"


def _delete_old_files(context: CodeeMainContext, used_chat: str) -> None:
    """Delete the files of the chats that nobody used for a long time."""
    oldest = (datetime.now(timezone.utc) - KEEP_FILES).isoformat()
    with closing(get_db_connection(context)) as conn:
        for folder in _files_dir(context).glob("*/"):
            [newest] = conn.execute(
                "SELECT MAX(created_at) FROM agent_requests WHERE chat_id = ?",
                (folder.name,)).fetchone()
            # No message yet: another request saves its files at this moment.
            if newest and newest < oldest and folder.name != used_chat:
                shutil.rmtree(folder, ignore_errors=True)


def _skill_prompt(context: CodeeMainContext, request: AgentRequest) -> str:
    """How the chat's agent is told to run a skill, empty for other texts."""
    command = _SKILL_COMMAND.fullmatch(request.message.strip())
    if command is None:
        return ""
    slug, argument = command[1], command[2] or ""
    path = skills_dir() / slug / "SKILL.md"
    if not path.is_file():
        return ""
    agent = build_coding_agent(context.settings, project_root(),
                               CodingAgent(request.provider))
    return agent.skill_prompt(slug, path, argument, skill_argument_name(path))


def _own_messages(context: CodeeMainContext, user: str,
                  chat_id: str) -> list[AgentRequest]:
    """The messages of a chat in which this user can write."""
    agent_requests.init(context)
    messages = chat_messages(context, chat_id)
    if not messages:
        raise ChatError("This chat does not exist", 400)
    owner = messages[0].owner
    if owner != user:
        raise ChatError(_not_owner_note(owner), 403)
    return messages


def _not_owner_note(owner: str) -> str:
    return (f"This is a chat of {owner}. You can read it, but only the owner "
            "can write here.")


def _last_if_ready(context: CodeeMainContext, user: str,
                   chat_id: str) -> AgentRequest:
    """The last message, if the chat can take the next one from this user."""
    messages = _own_messages(context, user, chat_id)
    if messages[-1].status in (QUEUED, RUNNING):
        raise ChatError(STILL_OPEN)
    if _is_forgotten(messages):
        raise ChatError(FORGOTTEN)
    return messages[-1]


def _check_not_paused(context: CodeeMainContext) -> None:
    if is_paused(context):
        raise ChatError(PAUSED)


def _new_chat_agent(context: CodeeMainContext, agent: str) -> str:
    if not agent:
        return load_settings(context.data_dir).coding_agent.value
    if agent not in chat_agents(context):
        raise ChatError("Codee cannot run this agent.", 400)
    return agent


def chat_agents(context: CodeeMainContext) -> list[str]:
    """The agents that a new chat can use: the installed ones and the default.

    The default first, then in the order of ``CODING_AGENTS``.
    """
    default = load_settings(context.data_dir).coding_agent
    return [default.value, *(agent.value for agent in installed_coding_agents()
                             if agent != default)]


def _check_model(model: str) -> None:
    if model and not agent_requests.MODEL_CODE.fullmatch(model):
        raise ChatError("This is not a model code.", 400)


def _is_forgotten(messages: list[AgentRequest]) -> bool:
    last = messages[-1]
    return _has_answer(messages) and not _has_session(
        last.provider, last.session_id)


def _has_answer(messages: list[AgentRequest]) -> bool:
    return any(message.status == SUCCEEDED for message in messages)


def _has_session(provider: str, session_id: str) -> bool:
    return CODING_AGENTS[CodingAgent(provider)].has_session(
        session_id, project_root())


def _parts(message: AgentRequest, steps: list[PeepEntry]) -> list[dict]:
    """The question and the answer of one row, as the page shows them."""
    seconds = None
    if message.started_at and message.finished_at:
        work = _time(message.finished_at) - _time(message.started_at)
        seconds = int(work.total_seconds())
    return [
        {"id": f"{message.id}-q", "role": "user", "text": message.message,
         "files": [file["name"] for file in json.loads(message.files)]},
        {"id": message.id, "role": "assistant",
         "status": _status(message.status, message.error),
         "text": message.response, "error": message.error,
         "started_at": message.started_at or message.created_at,
         "seconds": seconds,
         "steps": [{"kind": step.kind, "text": step.text}
                   for step in steps]}]


def _status(status: str, error: str) -> str:
    if status == SUCCEEDED:
        return "done"
    if status == CANCELLED:
        # With an error text, Codee stopped it and not the user.
        return "failed" if error else "stopped"
    return status


def _title(text: str, files: str) -> str:
    """The first line of the first message, or the name of its first file."""
    lines = text.strip().splitlines()
    return clip(lines[0] if lines else json.loads(files)[0]["name"],
                MAX_TITLE)


def _steps(messages: list[AgentRequest]) -> dict[str, list[PeepEntry]]:
    """The steps of each message that started, by its id."""
    last = messages[-1]
    ended = [message for message in messages
             if message.started_at and message.finished_at]
    times = tuple((message.started_at, message.finished_at)
                  for message in ended)
    read = _read_steps
    if ended and (datetime.now(timezone.utc) - _time(ended[-1].finished_at)
                  > STEPS_SETTLE):
        read = _settled_steps
    found = {}
    for message, steps in zip(ended, read(last.provider, last.session_id,
                                          times)):
        found[message.id] = _without_result(steps, message)
    if last.status == RUNNING:
        found[last.id] = agent_requests.steps(last, _time(last.started_at))
    return {key: steps[-MAX_STEPS:] for key, steps in found.items()}


def _read_steps(provider: str, session_id: str,
                times: tuple[tuple[str, str], ...]) -> list[list[PeepEntry]]:
    """The steps in each start and end time, from one read of the session."""
    if not times:
        return []
    entries = agent_requests.session_entries(provider, session_id)
    return [agent_requests.steps_between(entries, _time(start), _time(end))
            for start, end in times]


# The open pages ask each second, and these steps do not change any more.
_settled_steps = lru_cache(maxsize=100)(_read_steps)


def _without_result(steps: list[PeepEntry],
                    message: AgentRequest) -> list[PeepEntry]:
    """``steps`` without the texts at the end that are the answer itself.

    Or the error: Claude Code writes an API error as a text of the agent.
    """
    result = message.response or message.error
    count = len(steps)
    while count and steps[count - 1].kind == "text" and (
            steps[count - 1].text.removesuffix(" …") in result):
        count -= 1
    return steps[:count]


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)
