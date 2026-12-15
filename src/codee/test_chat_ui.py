"""The state of the chat page and the Dashboard block, with the real chat store and a fake agent."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from codee import chat_ui
from codee.admin import app
from codee.chat_ui import ChatState
from codee.lib.runtime_control import is_paused, set_paused
from codee.lib.test_chats import ANN, BOB, ChatCase, FakeAgent
from codee.model_select import ModelOption
from codee_agent_abstract.provider import AgentModel
from codee_main_context.context import CodingAgent, Settings, save_settings

GPT = {"id": "gpt-6-astra", "name": "GPT-6 Astra"}
VIEWER = "https://viewer.example/{session_id}"


class FakeState(SimpleNamespace):
    """What ``ChatState.follow`` uses of a Reflex state."""

    def __init__(self, path: str = "/chat/", chat_id: str = "") -> None:
        super().__init__(
            _watch=0, _list_size=chat_ui.LIST_SIZE, _user=lambda: ANN,
            _route=lambda: ChatState._route(self), assigned=[],
            router=SimpleNamespace(
                url=SimpleNamespace(path=path,
                                    query_parameters={"id": chat_id}),
                session=SimpleNamespace(client_token="tab")))
        for name, field in ChatState.get_fields().items():
            if name in chat_ui._view(ANN, "/chat", "", 1):
                self.__dict__[name] = field.default_value()
        self.__dict__["picked_agent"] = ""
        self.assigned.clear()

    def __setattr__(self, name, value) -> None:
        super().__setattr__(name, value)
        self.assigned.append(name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None


class ChatPageTest(ChatCase):
    def setUp(self) -> None:
        super().setUp()
        for patcher in (
                patch.object(chat_ui._service, "context", self.context),
                patch.object(chat_ui._service, "session_viewer", VIEWER),
                patch.object(FakeAgent, "DISPLAY_NAME", "Claude Code")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def view(self, chat_id: str, user: str = ANN, size: int = 50) -> dict:
        return chat_ui._view(user, "/chat", chat_id, size)

    def follow(self, state: FakeState, ticks: int = 3,
               tabs: tuple[str, ...] = ("tab",), between=None) -> int:
        """Run the loop for some ticks. Returns how many it did."""
        done = 0

        async def sleep(_seconds) -> None:
            nonlocal done
            done += 1
            if between:
                between(done)
            if done == ticks:
                raise asyncio.CancelledError

        namespace = SimpleNamespace(token_to_sid=dict.fromkeys(tabs, "sid"))
        with patch.object(app, "_event_namespace", namespace), \
                patch("codee.chat_ui.asyncio.sleep", sleep):
            try:
                asyncio.run(ChatState.follow.fn(state))
            except asyncio.CancelledError:
                pass
        return done

    def test_an_answered_chat(self) -> None:
        chat_id = self.ask("hello")
        view = self.view(chat_id)
        self.assertEqual(view["title"], "hello")
        self.assertEqual(view["details"], "Claude Code")
        self.assertEqual(view["viewer_url"],
                         f"https://viewer.example/{self.calls[0][1]}")
        self.assertEqual(view["messages"][-1]["steps"],
                         [{"kind": "tool", "text": "Bash: 1"}])
        self.assertEqual((view["steps"], view["note"], view["missing"]),
                         ([], "", False))

    def test_the_steps_of_an_open_message_are_separate(self) -> None:
        chat_id = self.start("hello")
        before = self.view(chat_id)
        self.log(self.calls[0][1], "tool", "Bash: next")
        after = self.view(chat_id)
        self.assertEqual(before["messages"], after["messages"])
        self.assertEqual([step["text"] for step in after["steps"]],
                         ["Bash: 1", "Bash: next"])

    def test_no_viewer_link_without_a_session(self) -> None:
        self.assertEqual(self.view(self.send("hello"))["viewer_url"], "")

    def test_the_chat_of_a_colleague_is_read_only(self) -> None:
        chat_id = self.start("hello")
        set_paused(self.context, True)
        view = self.view(chat_id, BOB)
        self.assertEqual(view["details"], f"{ANN} · Claude Code")
        self.assertEqual(
            (view["note"], view["note_action"]),
            (f"This is a chat of {ANN}. You can read it, but only the owner "
             "can write here.", "Start a new chat"))

    def test_a_forgotten_chat_is_read_only(self) -> None:
        chat_id = self.ask("hello")
        FakeAgent.sessions.clear()
        view = self.view(chat_id)
        self.assertEqual(view["note"], "Codee does not remember this chat any "
                                       "more. You can still read it.")
        self.assertEqual(view["viewer_url"], "")

    def test_pause_keeps_stop_during_an_answer(self) -> None:
        chat_id = self.start("hello")
        set_paused(self.context, True)
        self.assertEqual(self.view(chat_id)["note"], "")
        self.finish()
        self.assertEqual(self.view(chat_id)["note_action"], "Unpause")
        self.assertEqual(self.view("")["note_action"], "Unpause")

    def test_an_unknown_chat(self) -> None:
        self.assertTrue(self.view("no-such-chat")["missing"])
        self.assertFalse(self.view("")["missing"])

    def test_unpause_does_not_pause_again(self) -> None:
        # A colleague unpaused Codee one moment before.
        ChatState.run_note_action.fn(SimpleNamespace(read_only=False))
        self.assertFalse(is_paused(self.context))

    def test_a_refused_action_shows_its_reason(self) -> None:
        chat_id = self.ask("hello")
        state = SimpleNamespace(chat_id=chat_id, _user=lambda: BOB)
        with patch("codee.chat_ui.rx.toast.error") as toast:
            ChatState._act(state, chat_ui.chats.stop)
        self.assertIn(f"This is a chat of {ANN}", toast.call_args[0][0])

    def test_the_loop_assigns_only_changes(self) -> None:
        state = FakeState(chat_id=self.ask("hello"))
        self.assertEqual(
            self.follow(state, between=lambda _: state.assigned.append("|")),
            3)
        first = state.assigned.index("|")
        self.assertIn("messages", state.assigned[:first])
        self.assertEqual(state.assigned[first:], ["|"] * 3)

    def test_the_loop_ends_with_the_page(self) -> None:
        closed = FakeState()
        self.assertEqual(self.follow(closed, tabs=()), 0)
        # A cut connection looks the same, and the page must not go empty.
        self.assertNotIn("page", closed.assigned)

        left = FakeState()

        def leave(_tick: int) -> None:
            left.router.url.path = "/skills/"

        self.assertEqual(self.follow(left, between=leave), 1)
        self.assertEqual(left.page, "")

    def test_a_new_loop_ends_the_earlier_one(self) -> None:
        state = FakeState()

        def start_again(_tick: int) -> None:
            state._watch += 1

        self.assertEqual(self.follow(state, between=start_again), 1)
        self.assertEqual(state.page, "/chat")

    def test_the_loop_continues_after_a_failed_read(self) -> None:
        state = FakeState()
        with patch("codee.chat_ui._view",
                   side_effect=[OSError("locked"), {"title": "ok"}]):
            self.follow(state, ticks=2)
        self.assertEqual(state.title, "ok")

    def test_the_list_has_the_state_or_the_age(self) -> None:
        done = self.ask("first line\nsecond line")
        running = self.start("hello")
        rows = self.view(done)["chats"]
        self.assertEqual(rows, [
            {"id": running, "title": "hello", "state": "Codee is working",
             "age": "1 minute ago"},
            {"id": done, "title": "first line", "state": "",
             "age": "1 minute ago"}])
        self.finish()
        self.send("next", done)
        self.assertEqual([row["state"] for row in self.view("")["chats"]],
                         ["Waiting for a free agent", ""])

    def test_the_chat_of_a_colleague_is_not_in_the_list(self) -> None:
        view = self.view(self.ask("hello"), BOB)
        self.assertEqual((view["title"], view["chats"]), ("hello", []))

    def test_show_more(self) -> None:
        for text in "abc":
            self.ask(text)
        view = self.view("", size=2)
        self.assertEqual([row["title"] for row in view["chats"]], ["c", "b"])
        self.assertTrue(view["has_more"])
        self.assertFalse(self.view("", size=3)["has_more"])

        state = FakeState()
        self.assertIs(ChatState.show_more.fn(state), ChatState.follow)
        self.assertEqual(state._list_size, 100)

    def test_the_dashboard_has_the_last_chats(self) -> None:
        chat_ids = [self.ask(text) for text in "abcd"]
        # The address of the Dashboard has no chat, also with an id in it.
        state = FakeState(path="/", chat_id=chat_ids[0])
        self.follow(state, ticks=1)
        self.assertEqual((state.page, state.chat_id), ("/", ""))
        self.assertEqual([row["title"] for row in state.chats],
                         ["d", "c", "b"])

    def load_models(self, state: FakeState, models: list[dict]) -> list[str]:
        """Open the selection. Returns the agents that were asked."""
        with patch.object(chat_ui._service, "list_agent_models",
                          return_value=models) as ask:
            asyncio.run(ChatState.load_models.fn(state))
        self.assertFalse(state.models_loading)
        return [call.args[0] for call in ask.call_args_list]

    def test_the_models_are_of_the_agent_that_answers(self) -> None:
        state = FakeState()
        state.models, state._models_agent = [], ""
        save_settings(self.context.data_dir,
                      Settings(coding_agent=CodingAgent.CODEX))
        self.assertEqual(self.load_models(state, [GPT]), ["codex"])
        self.assertEqual([model.id for model in state.models], ["gpt-6-astra"])
        # An open chat keeps its agent. This agent gives no list.
        state.agent = "claude_code"
        self.assertEqual(self.load_models(state, []), ["claude_code"])
        self.assertEqual(state.models, [])

    def test_an_open_chat_has_the_model_of_its_last_message(self) -> None:
        chat_id = self.send("hello", model="opus")
        view = self.view(chat_id)
        self.assertEqual(
            (view["agent"], view["last_model"], view["last_model_name"]),
            ("claude_code", "opus", "opus"))
        with patch.dict(chat_ui._service._models_cache, {
                CodingAgent.CLAUDE_CODE: [AgentModel("opus", "Latest Opus")]}):
            self.assertEqual(self.view(chat_id)["last_model_name"],
                             "Latest Opus")
        self.assertEqual(self.view("")["last_model"], "")

    def test_the_selected_model(self) -> None:
        state = ChatState(_reflex_internal_init=True)
        self.assertEqual((state.model, state.model_label),
                         ("", "Default model"))
        state.last_model, state.last_model_name = "opus", "Latest Opus"
        self.assertEqual((state.model, state.model_label),
                         ("opus", "Latest Opus"))
        state.picked_model = ""
        self.assertEqual((state.model, state.model_label),
                         ("", "Default model"))
        state.models = [ModelOption(**GPT)]
        state.picked_model = "gpt-6-astra"
        self.assertEqual(state.model_label, "GPT-6 Astra")
        state.picked_model = "new-model"
        self.assertEqual(state.model_label, "new-model")

    def test_the_search_of_the_models(self) -> None:
        state = ChatState(_reflex_internal_init=True)
        state.models = [ModelOption(**GPT)]
        for query, found, typed in (
                ("", 1, ""), (" ASTRA ", 1, "ASTRA"), ("gpt-6-astra", 1, ""),
                ("new-model", 0, "new-model")):
            state.model_query = query
            self.assertEqual((len(state.found_models), state.typed_model),
                             (found, typed), query)

    def test_a_selection_ends_when_a_chat_opens(self) -> None:
        state = FakeState(path="/")
        state.page, state.last_model = "/chat", "opus"  # of the page before
        state.picked_model = "haiku"
        ChatState.open_input.fn(state)
        self.assertEqual((state.picked_model, state.last_model), (None, ""))

        state.page, state.last_model = "/", "opus"
        ChatState.open_input.fn(state)
        self.assertEqual(state.last_model, "opus")

    def test_the_agent_of_a_new_chat(self) -> None:
        state = FakeState()
        state.models, state._models_agent = [], ""
        with patch.object(chat_ui.chats, "chat_agents",
                          return_value=["claude_code", "codex"]):
            ChatState.open_input.fn(state)
        self.assertEqual([option["id"] for option in state.agent_options],
                         ["claude_code", "codex"])
        ChatState.pick_model.fn(state, "haiku")
        ChatState.pick_agent.fn(state, "codex")
        self.assertEqual((state.picked_agent, state.picked_model),
                         ("codex", None))
        self.assertEqual(self.load_models(state, [GPT]), ["codex"])
        # The default agent is "", so a later change of Settings applies.
        ChatState.pick_agent.fn(state, "claude_code")
        self.assertEqual(state.picked_agent, "")

    def test_the_name_of_the_selected_agent(self) -> None:
        state = ChatState(_reflex_internal_init=True)
        self.assertEqual(state.agent_name, "")
        state.agent_options = [{"id": "claude_code", "label": "Claude Code"},
                               {"id": "codex", "label": "Codex"}]
        self.assertEqual(state.agent_name, "Claude Code")
        state.picked_agent = "codex"
        self.assertEqual(state.agent_name, "Codex")

    def test_send_again_uses_the_selected_model(self) -> None:
        self.error = RuntimeError("no such model")
        chat_id = self.ask("hello", model="wrong")
        state = SimpleNamespace(chat_id=chat_id, _user=lambda: ANN,
                                model="haiku")
        state._act = lambda *args: ChatState._act(state, *args)
        ChatState.send_again.fn(state)
        self.assertEqual(self.view(chat_id)["last_model"], "haiku")
