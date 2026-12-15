"""The chat page of the admin UI, and the chat block of the Dashboard.

The chats themselves are in ``lib.chats``.
"""
import asyncio
from collections.abc import Callable
from typing import Any

import reflex as rx
from reflex_base.components.component import NoSSRComponent, field
from reflex_base.event import EventHandler, no_args_event_spec
from reflex_base.vars.base import Var

from codee.admin_service import AdminService, relative_age_label
from codee.coding_agents import agent_label
from codee.lib import chats
from codee.lib.runtime_control import is_paused, set_paused
from codee.lib.web_access import LOCAL_USER, signed_in_user
from codee.model_select import ModelOption, model_select
from codee_main_context.context import CodingAgent, load_settings
from codee_main_context.logging import get_logger

log = get_logger(__name__)

CHAT_ROUTE = "/chat"
DASHBOARD_ROUTE = "/"
# How many chats the list shows, and how many more each "Show more" adds.
LIST_SIZE = 50
DASHBOARD_CHATS = 3
# Wait time between two reads of the open chat, in seconds.
FOLLOW_INTERVAL = 1
DEFAULT_MODEL = "Default model"

# The state of a chat in the lists while Codee works in it.
OPEN_STATES = {"queued": "Waiting for a free agent",
               "running": "Codee is working"}

COMPONENT = rx.asset("codee_chat.jsx", shared=True)
STYLES = rx.asset("codee_chat.css", shared=True)

_service = AdminService()


class _ChatComponent(NoSSRComponent):
    library = COMPONENT.importable_path
    # Exact versions: a new minor version of assistant-ui can change its API.
    lib_dependencies: list[str] = [
        "@assistant-ui/react@0.15.40",
        "@assistant-ui/react-markdown@0.14.27",
        "remark-gfm@4.0.1",
    ]

    placeholder: Var[str] = field()
    auto_focus: Var[bool] = field()
    # Why the user cannot write now, in place of the input.
    note: Var[str] = field()
    note_action: Var[str] = field()
    model: Var[str] = field()
    agent: Var[str] = field()

    on_open: EventHandler[no_args_event_spec] = field()
    on_sent: EventHandler[lambda chat_id: [chat_id]] = field()
    on_note_action: EventHandler[no_args_event_spec] = field()

    def add_imports(self) -> dict[str, str]:
        return {"": STYLES.importable_path}


class Chat(_ChatComponent):
    tag = "CodeeChat"

    chat: Var[str] = field()
    messages: Var[list[dict[str, Any]]] = field()
    steps: Var[list[dict[str, str]]] = field()

    on_stop: EventHandler[no_args_event_spec] = field()
    on_send_again: EventHandler[no_args_event_spec] = field()


class ChatInput(_ChatComponent):
    tag = "CodeeChatInput"


class ChatState(rx.State):
    # The route that the values below are for, empty before the first read. A
    # page that opens must not show the values of the page before it.
    page: str = ""
    # The chats of the user, see _chat_list.
    chats: list[dict[str, str]] = []
    has_more: bool = False
    chat_id: str = ""
    missing: bool = False
    title: str = ""
    details: str = ""
    viewer_url: str = ""
    messages: list[dict[str, Any]] = []
    # The steps of the open message. They change often, the messages do not.
    steps: list[dict[str, str]] = []
    read_only: bool = False
    note: str = ""
    note_action: str = ""
    # The agent of the open chat and the model of its last message. Empty for a
    # new chat: the default agent and its default model.
    agent: str = ""
    last_model: str = ""
    last_model_name: str = ""
    # What the user selected after the chat opened. "" is the default model.
    picked_model: str | None = None
    models: list[ModelOption] = []
    models_loading: bool = False
    model_query: str = ""
    _models_agent: str = ""
    # The agents for a new chat, as {"id", "label"}, the default first.
    agent_options: list[dict[str, str]] = []
    # The agent that the user selected for a new chat. "" is the default.
    picked_agent: str = ""
    _watch: int = 0
    _list_size: int = LIST_SIZE

    @rx.var
    def model(self) -> str:
        if self.picked_model is None:
            return self.last_model
        return self.picked_model

    @rx.var
    def model_label(self) -> str:
        if not self.model:
            return DEFAULT_MODEL
        for option in self.models:
            if option.id == self.model:
                return option.name
        return (self.last_model_name if self.model == self.last_model
                else self.model)

    @rx.var
    def agent_name(self) -> str:
        """The agent of a new chat, as the agent menu shows it."""
        for option in self.agent_options:
            if option["id"] == self.picked_agent:
                return option["label"]
        options = self.agent_options
        return options[0]["label"] if options else ""

    @rx.var
    def found_models(self) -> list[ModelOption]:
        query = self.model_query.strip().lower()
        return [option for option in self.models
                if query in f"{option.name} {option.id}".lower()]

    @rx.var
    def typed_model(self) -> str:
        """The text of the search field, if it is not a code of the list."""
        query = self.model_query.strip()
        is_listed = any(option.id == query for option in self.models)
        return "" if is_listed else query

    @rx.event(background=True)
    async def follow(self) -> None:
        """Show the list and the chat of the address, and keep them live.

        Each action of the user starts this again, so its result shows at once.
        The earlier loop then ends, and its last read is not used.
        """
        from codee.admin import app  # admin imports this module

        async with self:
            self._watch += 1
            watch = self._watch
            user = self._user()
            page = self._route()
            chat_id, size = "", DASHBOARD_CHATS
            if page == CHAT_ROUTE:
                chat_id = self.router.url.query_parameters.get("id", "")
                size = self._list_size
        while True:
            view = None
            try:
                view = await asyncio.to_thread(_view, user, page, chat_id,
                                               size)
            except Exception:
                # One failed read must not end the loop.
                log.exception("Cannot read the chat %s", chat_id)
            async with self:
                if self._watch != watch:
                    return
                if self._route() != page:
                    self.page = ""  # the next visit can be a different chat
                    return
                # The tab is closed. After a cut connection, Reflex connects
                # again and runs on_load.
                if (self.router.session.client_token
                        not in app.event_namespace.token_to_sid):
                    return
                for name, value in (view or {}).items():
                    # Reflex sends each assigned value, also when it is equal.
                    if getattr(self, name) != value:
                        setattr(self, name, value)
            await asyncio.sleep(FOLLOW_INTERVAL)

    @rx.event
    def sent(self, chat_id: str) -> Any:
        if chat_id != self.chat_id:
            return rx.redirect(f"{CHAT_ROUTE}?id={chat_id}")
        return ChatState.follow

    @rx.event
    def open_input(self) -> None:
        """A chat or a page opened: a selection from before is not valid.

        Not part of ``follow``, which also runs after a cut connection.
        """
        self.picked_model = None
        self.picked_agent = ""
        self.agent_options = [
            {"id": agent, "label": agent_label(CodingAgent(agent))}
            for agent in chats.chat_agents(_service.context)]
        if self.page != self._route():
            # The Dashboard shows its input before the first read.
            self.agent = self.last_model = self.last_model_name = ""

    @rx.event
    def set_model_query(self, value: str) -> None:
        self.model_query = value

    @rx.event
    def pick_model(self, model: str) -> None:
        self.picked_model = model

    @rx.event
    def pick_agent(self, agent: str) -> None:
        if agent == self.agent_options[0]["id"]:
            agent = ""  # the default agent of the settings, when it changes
        if agent != self.picked_agent:
            # A model of one agent is not valid for another one.
            self.picked_agent = agent
            self.picked_model = None

    @rx.event
    def open_models(self, is_open: bool) -> Any:
        self.model_query = ""
        return ChatState.load_models if is_open else None

    @rx.event(background=True)
    async def load_models(self) -> None:
        async with self:
            # From the file, as chats.send reads it: the settings of _service
            # do not change when the user saves the Settings page.
            agent = self.agent or self.picked_agent or load_settings(
                _service.context.data_dir).coding_agent.value
            if self._models_agent != agent:
                self._models_agent = agent
                self.models = []
            self.models_loading = not self.models
        # An agent that cannot answer gives an empty list.
        models = await asyncio.to_thread(_service.list_agent_models, agent)
        async with self:
            if self._models_agent == agent:
                self.models = [ModelOption(**model) for model in models]
                self.models_loading = False

    @rx.event
    def show_more(self) -> Any:
        self._list_size += LIST_SIZE
        return ChatState.follow

    @rx.event
    def stop(self) -> Any:
        return self._act(chats.stop)

    @rx.event
    def send_again(self) -> Any:
        return self._act(chats.send_again, self.model)

    @rx.event
    def run_note_action(self) -> Any:
        """The button next to ``note``: a new chat, or Unpause."""
        if self.read_only:
            return rx.redirect(CHAT_ROUTE)
        # Not a toggle: a colleague can unpause at the same time.
        set_paused(_service.context, False)
        return ChatState.follow

    def _act(self, action: Callable[..., None], *args: str) -> Any:
        try:
            action(_service.context, self._user(), self.chat_id, *args)
        except chats.ChatError as error:
            return [rx.toast.error(str(error)), ChatState.follow]
        return ChatState.follow

    def _user(self) -> str:
        return signed_in_user(self.router.headers.raw_headers) or LOCAL_USER

    def _route(self) -> str:
        return self.router.url.path.rstrip("/") or DASHBOARD_ROUTE


def _view(user: str, page: str, chat_id: str,
          list_size: int) -> dict[str, Any]:
    """The values of ``ChatState`` for one page. No chat id is a new chat."""
    chat = chats.get_chat(_service.context, user, chat_id) if chat_id else None
    view = {"page": page, "chat_id": chat_id,
            "missing": bool(chat_id) and chat is None,
            "title": "", "details": "", "viewer_url": "", "messages": [],
            "steps": [], "read_only": False, "note": "", "note_action": "",
            "agent": "", "last_model": "", "last_model_name": ""}
    is_open = False
    if chat:
        *earlier, last = chat["messages"]
        is_open = last["status"] in ("queued", "running")
        if is_open:
            view["steps"] = last["steps"]
            last = {**last, "steps": []}
        view["messages"] = [*earlier, last]
        view["title"] = chat["title"]
        view["agent"] = chat["agent"]
        view["last_model"] = chat["model"]
        view["last_model_name"] = _service.known_model_name(
            chat["agent"], chat["model"])
        view["details"] = agent_label(CodingAgent(chat["agent"]))
        if chat["read_only"] == "other_owner":
            view["details"] = f"{chat['owner']} · {view['details']}"
        if _service.session_viewer and chat["session_id"]:
            view["viewer_url"] = _service.session_viewer.format(
                session_id=chat["session_id"])
        if chat["read_only"]:
            view |= {"read_only": True, "note": chats.read_only_note(chat),
                     "note_action": "Start a new chat"}
    # During an answer, the input stays, because Stop is in it.
    if not view["note"] and not is_open and is_paused(_service.context):
        view |= {"note": chats.PAUSED, "note_action": "Unpause"}
    return view | _chat_list(user, list_size)


def _chat_list(user: str, size: int) -> dict[str, Any]:
    # One more than the page shows, to know if there are more.
    found = chats.list_chats(_service.context, user, limit=size + 1)
    return {"has_more": len(found) > size, "chats": [
        {"id": chat["id"], "title": chat["title"],
         "state": OPEN_STATES.get(chat["status"], ""),
         "age": relative_age_label(chat["updated_at"])}
        for chat in found[:size]]}


def _model_select() -> rx.Component:
    return model_select(
        label=ChatState.model_label, query=ChatState.model_query,
        set_query=ChatState.set_model_query,
        custom_query=ChatState.typed_model, choose=ChatState.pick_model,
        options=ChatState.found_models, loading=ChatState.models_loading,
        default_label=DEFAULT_MODEL, on_open_change=ChatState.open_models,
        trigger=rx.el.button(
            rx.el.span(ChatState.model_label, class_name="cc-cut"),
            rx.icon("chevron-down", size=14), type="button",
            title=f"Model: {ChatState.model_label}",
            aria_label=f"Model: {ChatState.model_label}",
            class_name="cc-model"))


def _agent_select() -> rx.Component:
    return rx.menu.root(
        rx.menu.trigger(rx.el.button(
            rx.el.span(ChatState.agent_name, class_name="cc-cut"),
            rx.icon("chevron-down", size=14), type="button",
            title=f"Agent: {ChatState.agent_name}",
            aria_label=f"Agent: {ChatState.agent_name}",
            class_name="cc-model")),
        rx.menu.content(rx.foreach(
            ChatState.agent_options,
            lambda option: rx.menu.item(
                option["label"],
                on_click=ChatState.pick_agent(option["id"])))))


def _composer_props() -> dict[str, Any]:
    return {"note": ChatState.note, "note_action": ChatState.note_action,
            "model": ChatState.model, "on_open": ChatState.open_input,
            "on_note_action": ChatState.run_note_action,
            "on_sent": ChatState.sent}


def _new_chat_input(**props: Any) -> rx.Component:
    return ChatInput.create(_agent_select(), _model_select(),
                            agent=ChatState.picked_agent,
                            placeholder="Ask a question or give Codee a task",
                            **{**_composer_props(), **props})


def _new_chat() -> rx.Component:
    return rx.el.div(
        rx.el.h1("What can Codee do for you?"),
        _new_chat_input(auto_focus=True),
        class_name="cc-start")


def _missing_chat() -> rx.Component:
    return rx.el.div(
        rx.el.h1("This chat does not exist"),
        rx.link("Start a new chat", href=CHAT_ROUTE, class_name="cc-new"),
        class_name="cc-start")


def _open_chat() -> rx.Component:
    return rx.fragment(
        rx.el.header(
            rx.el.h1(ChatState.title, title=ChatState.title),
            rx.el.small(ChatState.details),
            rx.cond(ChatState.viewer_url != "", rx.link(
                rx.icon("external-link", size=16), href=ChatState.viewer_url,
                is_external=True, class_name="cc-icon",
                title="Open in session viewer",
                aria_label="Open in session viewer")),
            class_name="cc-head"),
        Chat.create(
            _model_select(),
            # Without the key, the text typed in one chat shows in the next.
            key=ChatState.chat_id, chat=ChatState.chat_id,
            messages=ChatState.messages, steps=ChatState.steps,
            placeholder="Reply to Codee", auto_focus=True,
            on_stop=ChatState.stop, on_send_again=ChatState.send_again,
            **_composer_props()))


def _list_item(chat: rx.Var[dict[str, str]]) -> rx.Component:
    return rx.link(
        rx.el.span(chat["title"], class_name="cc-cut"),
        rx.el.small(rx.cond(
            chat["state"] != "",
            rx.fragment(rx.el.span(class_name="cc-pulse"), chat["state"]),
            chat["age"])),
        href=_chat_url(chat), key=chat["id"], title=chat["title"],
        aria_current=rx.cond(chat["id"] == ChatState.chat_id, "page", "false"),
        class_name="cc-item")


def _list() -> rx.Component:
    return rx.el.nav(
        rx.link(rx.icon("plus", size=16), "New chat", href=CHAT_ROUTE,
                class_name="cc-new"),
        rx.foreach(ChatState.chats, _list_item),
        rx.cond(ChatState.chats.length() == 0, rx.el.p(
            "Your chats will show here.", class_name="cc-note")),
        rx.cond(ChatState.has_more, rx.el.button(
            "Show more", type="button", on_click=ChatState.show_more,
            class_name="cc-button")),
        aria_label="Your chats", class_name="cc-list")


def chat_view() -> rx.Component:
    return rx.el.div(
        rx.cond(ChatState.page == CHAT_ROUTE, rx.fragment(
            _list(),
            rx.el.div(
                rx.cond(
                    ChatState.chat_id == "", _new_chat(),
                    rx.cond(ChatState.missing, _missing_chat(), _open_chat())),
                class_name="cc-main"))),
        class_name="cc-page")


def _recent_chat(chat: rx.Var[dict[str, str]]) -> rx.Component:
    return rx.link(
        rx.cond(chat["state"] != "", rx.el.span(
            class_name="cc-pulse", role="img", title=chat["state"],
            aria_label=chat["state"])),
        rx.el.span(chat["title"], class_name="cc-cut"),
        href=_chat_url(chat), key=chat["id"], title=chat["title"],
        class_name="cc-chip")


def dashboard_chat() -> rx.Component:
    """The input for a new chat, and the last chats of the user."""
    is_read = ChatState.page == DASHBOARD_ROUTE
    return rx.el.div(
        # The input does not wait for the first read: a user can type at once,
        # also when the chats cannot be read.
        _new_chat_input(note=rx.cond(is_read, ChatState.note, "")),
        rx.cond(is_read & (ChatState.chats.length() > 0), rx.el.nav(
            rx.el.span("Your last chats"),
            rx.foreach(ChatState.chats, _recent_chat),
            rx.link("All chats", href=CHAT_ROUTE),
            aria_label="Your last chats", class_name="cc-recent")),
        class_name="cc-dashboard")


def _chat_url(chat: rx.Var[dict[str, str]]) -> str:
    return f"{CHAT_ROUTE}?id={chat['id']}"
