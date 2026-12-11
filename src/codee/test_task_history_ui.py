"""The state of the page Task history, with the real database."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext, Settings
from codee_tasks_abstract.history import TaskComment, TaskHistory, TaskMove

from codee import task_history_ui as ui
from codee.admin import app
from codee.lib import task_history
from codee.lib.task_path import Workflow

READY, WORK, REVIEW, DONE = ORDER = (
    "Ready", "In progress", "CR needed", "Done")
START = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def _at(minute: float) -> str:
    return (START + timedelta(minutes=minute)).isoformat()


@pytest.fixture
def service(tmp_path):
    context = CodeeMainContext(data_dir=tmp_path)
    service = SimpleNamespace(
        context=context, load_settings=Settings,
        session_viewer="https://viewer.example/{session_id}",
        task_url=lambda: lambda key: f"https://jira.example/{key}",
        task_workflow=Mock(return_value=Workflow(
            ORDER, frozenset({READY, WORK}), frozenset({DONE}))))
    with patch.object(ui, "_service", service), \
            patch("requests.sessions.Session.request",
                  side_effect=AssertionError("The page asks the provider")):
        yield service


def _task(*moves, key="DEMO-1", parent="", comments=()) -> TaskHistory:
    """Each move is ``(minute, status, author)``."""
    return TaskHistory(
        key, parent, "Calendar" if parent else "", "Share", "Story",
        moves[-1][1], _at(moves[-1][0]),
        [TaskMove(_at(minute), status, author, author == "Codee")
         for minute, status, author in moves], list(comments))


def _save(service, *moves, key="DEMO-1", subtasks=(), **task) -> None:
    tasks = [_task(*moves, key=key, **task), *subtasks]
    task_history.save(service.context, key, [t.key for t in tasks], tasks)


def _comment(minute: float, author: str, text: str) -> TaskComment:
    """The text is also the id."""
    return TaskComment(text, _at(minute), author, author == "Codee", text,
                       f"**{text}**")


def _run(service, start: float, end: float, status="succeeded", response="",
         error=None) -> None:
    task_history.init(service.context)
    with get_db_connection(service.context) as conn:
        conn.execute(
            "INSERT INTO runs (skill_name, trigger_type, session_id, status,"
            " started_at, ended_at, message, response, error) VALUES"
            " ('dev', 'issue', 's', ?, ?, ?, '/dev DEMO-1', ?, ?)",
            (status, _at(start), _at(end), response, error))


def _job(service, start: float) -> None:
    task_history.init(service.context)
    with get_db_connection(service.context) as conn:
        conn.execute("INSERT INTO active_jobs (session_id, message, started_at,"
                     " task_key) VALUES ('live', '/dev DEMO-1', ?, 'DEMO-1')",
                     (_at(start),))


def _read(key="DEMO-1", minute: float = 1000, earlier=None) -> dict:
    return ui._Reader(key, earlier).read(START + timedelta(minutes=minute))


def _details(entry_id: str, key="DEMO-1", minute: float = 1000) -> ui.Details:
    return ui._Reader(key, None, entry_id).read(
        START + timedelta(minutes=minute))["details"]


def test_the_path_of_a_returned_task(service) -> None:
    _save(service, (0, READY, "Anna"), (5, WORK, "Codee"),
          (65, REVIEW, "Codee"), (95, READY, "Anna"), (100, REVIEW, "Codee"),
          comments=[TaskComment("1", _at(94), "Anna", False, "Too slow", "")])
    _run(service, 5, 65, "failed")
    for minute in range(11):
        _run(service, 95 + minute / 10, 95 + minute / 10)
    view = _read(minute=160)

    first, second = view["rows"]
    assert first.line.id == ""
    assert [(s.id, s.column, s.skipped, s.is_first) for s in first.steps] == [
        ("step-0", 0, 0, True), ("step-1", 1, 0, False),
        ("step-2", 2, 0, False)]
    assert (first.steps[1].before, first.steps[1].after) == (
        "Moved here by Codee on", ". Stayed 1 h.")
    assert first.steps[0].before == "Created by Anna on"
    assert [s.failed for s in first.steps] == ["", "1 failed run", ""]
    line = second.line
    assert (line.id, line.title, line.reason, line.from_column,
            line.to_column) == ("line-3", "Returned to Ready", "Too slow", 2, 0)
    assert (line.before, line.after) == (
        "Anna moved it from CR needed to Ready on", ", after 30 min.")
    assert [s.runs for s in second.steps] == ["11 runs", ""]
    # The arrow passes the column In progress.
    assert (second.steps[1].skipped, second.steps[1].is_current) == (1, True)
    assert second.steps[1].after == ". Here for 1 h now."
    assert [(c.status, c.visits, c.time) for c in view["columns"]] == [
        (READY, "2 times", "10 min"), (WORK, "", "1 h"),
        (REVIEW, "2 times", "1 h 30 min")]
    numbers = view["numbers"]
    assert (numbers.returns, numbers.returned_from) == ("1", ["CR needed 1"])
    assert (numbers.time_label, numbers.time) == ("Time since start", "2 h 40 min")
    assert (numbers.runs, numbers.work, numbers.failed) == ("12", "1 h", "1 failed")
    assert (view["provider"], view["url"]) == (
        "Jira", "https://jira.example/DEMO-1")


def test_blocked_is_a_line_also_as_the_first_and_the_current_step(service):
    _save(service, (0, "Blocked", "Anna"))
    (row,), = [_read(minute=5)["rows"]]
    assert (row.line.title, row.line.is_current, row.steps) == (
        "Blocked now", True, [])

    _save(service, (0, READY, "Anna"), (5, WORK, "Codee"),
          (6, "Blocked", "Codee"), (126, WORK, "Anna"))
    row = _read()["rows"][1]
    assert (row.line.title, row.line.from_column, row.line.to_column) == (
        "Blocked for 2 h", 1, 1)


def test_the_parent_opens_its_history_only_if_it_is_saved(service) -> None:
    _save(service, (0, READY, "Anna"), key="DEMO-2", parent="DEMO-1")
    head = _read("DEMO-2")["head"]
    assert (head.parent, head.parent_is_saved, head.parent_url) == (
        "DEMO-1 Calendar", False, "https://jira.example/DEMO-1")

    _save(service, (0, READY, "Anna"))
    _save(service, (0, READY, "Anna"), key="DEMO-2", parent="DEMO-1")
    head = _read("DEMO-2")["head"]
    assert (head.parent_is_saved, head.parent_url) == (
        True, "/task-history?key=DEMO-1")


def test_a_long_path_shows_its_last_rows(service) -> None:
    moves = [(n, (WORK, READY)[n % 2], "Anna") for n in range(50)]
    _save(service, *moves)
    view = _read()
    assert (view["earlier_rows"], len(view["rows"])) == (6, ui.ROWS)
    assert view["rows"][0].line.id == ""  # its line is with the hidden rows
    assert len(_read(earlier=0)["rows"]) == 26

    # A new row does not move the first one that the user sees.
    reader = ui._Reader("DEMO-1", None)
    reader.read(START + timedelta(days=1))
    _save(service, *moves, (51, WORK, "Anna"), (52, READY, "Anna"))
    view = reader.read(START + timedelta(days=1))
    assert (view["earlier_rows"], len(view["rows"])) == (6, ui.ROWS + 1)


def test_the_path_is_built_again_only_after_a_change(service) -> None:
    _save(service, (0, READY, "Anna"))
    reader, now = ui._Reader("DEMO-1", None), START + timedelta(days=1)
    assert "rows" in reader.read(now)
    assert "rows" not in reader.read(now + timedelta(seconds=59))
    assert "rows" in reader.read(now + timedelta(seconds=60))  # the times
    _run(service, 1, 2)
    assert reader.read(now + timedelta(seconds=61))["numbers"].runs == "1"
    service.task_workflow.assert_called_once()


def test_a_return_shows_the_comment_of_the_mover_first(service) -> None:
    _save(service, (0, READY, "Anna"), (60, REVIEW, "Codee"),
          (90, READY, "Anna"), comments=[
              _comment(59, "Codee", "Done"), _comment(70, "Mark", "I look"),
              # Written after the move, so it is in the next step.
              _comment(92, "Anna", "Too slow")])
    details = _details("line-2")
    assert (details.reason_note, details.reason.author, details.reason.body) == (
        "", "Anna", "**Too slow**")
    assert [(c.author, c.by_codee, c.body) for c in details.comments] == [
        ("Codee", True, "**Done**"), ("Mark", False, "**I look**")]

    step = _details("step-1")
    assert (step.reason_note, step.reason.body) == ("", "")
    assert [c.id for c in step.comments] == ["Done", "I look"]


def test_a_return_with_the_comment_of_another_person(service) -> None:
    _save(service, (0, REVIEW, "Codee"), (90, READY, "Anna"),
          comments=[_comment(70, "Mark", "Too slow")])
    details = _details("line-1")
    assert (details.reason.author, details.comments) == ("Mark", [])


def test_a_return_with_only_the_answer_of_the_run(service) -> None:
    answer = "The *first* finding. " * 100
    _save(service, (0, REVIEW, "Codee"), (20, READY, "Codee"))
    _run(service, 10, 21, response=answer)
    details = _details("line-1")
    assert details.reason_note == (
        "No comment on this task. This is the answer of the Codee run:")
    assert (details.reason.author, details.reason.body) == ("", answer)


def test_a_return_with_only_changed_subtasks(service) -> None:
    subtask = _task((15, READY, "Mark"), key="DEMO-2", parent="DEMO-1")
    _save(service, (0, REVIEW, "Codee"), (20, READY, "Anna"),
          subtasks=[subtask])
    details = _details("line-1")
    assert details.reason_note == (
        "Anna wrote no comment. The subtasks below changed just before this "
        "move.")
    assert [(s.key, s.what, s.url) for s in details.subtasks] == [
        ("DEMO-2", "Added by Mark", "/task-history?key=DEMO-2")]

    # The subtasks changed before Blocked, not in it.
    _save(service, (0, REVIEW, "Codee"), (20, "Blocked", "Anna"),
          subtasks=[subtask])
    details = _details("line-1")
    assert "The subtasks below" in details.reason_note
    assert [s.key for s in details.subtasks] == ["DEMO-2"]


def test_a_return_with_no_reason(service) -> None:
    _save(service, (0, REVIEW, "Codee"), (90, READY, "Anna"))
    details = _details("line-1")
    assert details.reason_note == "No comment was written for this return."
    assert details == ui.Details(id="line-1", reason_note=details.reason_note)
    assert _details("step-0") == ui.Details(id="step-0")


@pytest.mark.parametrize("entry_id", [
    "line-0", "line-9", "step-", "step--1", "x", "step-1 OR 1"])
def test_details_that_do_not_exist(service, entry_id) -> None:
    _save(service, (0, READY, "Anna"), (5, WORK, "Codee"))
    assert _details(entry_id) == ui.Details()


def test_the_runs_of_a_step(service) -> None:
    _save(service, (0, WORK, "Codee"))
    _run(service, 1, 3, "failed", error="Limit reached")
    _job(service, 10)
    details = _details("step-0", minute=15)
    assert [(r.status, r.duration, r.error, r.session_url)
            for r in details.runs] == [
        ("failed", "2 min", "Limit reached", "https://viewer.example/s"),
        ("running", "5 min", "", "https://viewer.example/live")]
    assert details.runs[0].id > 0
    assert details.runs[1].id == 0  # no Run info
    assert details.earlier_runs.count == ""

    service.session_viewer = ""
    assert _details("step-0").runs[0].session_url == ""


def test_a_step_with_many_runs_shows_the_newest(service) -> None:
    _save(service, (0, WORK, "Codee"), subtasks=[
        _task((0, WORK, "Codee"), key="DEMO-2", parent="DEMO-1")])
    for minute in range(30):
        _run(service, minute, minute + 0.5,
             {3: "failed", 4: "killed"}.get(minute, "succeeded"))
    for key in ("DEMO-1", "DEMO-2"):  # the subtask has the runs of its parent
        details = _details("step-0", key, 2000)
        assert [r.at for r in details.runs] == [
            _at(minute) for minute in range(20, 30)]
        assert details.earlier_runs == ui.EarlierRuns(
            count="20 earlier runs",
            results="18 succeeded · 1 failed · 1 killed",
            start=_at(0), end=_at(19.5), url="/runs?search=DEMO-1")


def test_the_list_of_returns_has_also_the_hidden_ones(service) -> None:
    _save(service, *[(n, (WORK, READY)[n % 2], "Anna") for n in range(50)],
          (51, "Blocked", "Codee"))
    view = _read()
    returns = view["returns"]
    assert view["earlier_rows"] > 0
    assert len(returns) == 25  # Blocked is not a return
    assert (returns[0].id, returns[0].from_status, returns[0].to_status) == (
        "line-1", WORK, READY)


def test_the_subtasks_of_a_story(service) -> None:
    _save(service, (0, WORK, "Codee"), subtasks=[
        _task((0, REVIEW, "Codee"), (5, READY, "Codee"), key="DEMO-2",
              parent="DEMO-1"),
        _task((0, REVIEW, "Codee"), key="DEMO-3", parent="DEMO-1"),
        _task((7, DONE, "Anna"), key="DEMO-4", parent="DEMO-1")])
    assert [(s.key, s.status, s.color, s.returns, s.updated)
            for s in _read()["subtasks"]] == [
        ("DEMO-2", READY, "blue", "1 return", _at(5)),
        ("DEMO-3", REVIEW, "amber", "", _at(0)),
        ("DEMO-4", DONE, "green", "", _at(7))]


def test_a_task_that_is_not_saved(service) -> None:
    def found(key: str) -> str:
        view = _read(key)
        assert view == {"key": key, "found": view["found"], "provider": "Jira",
                        "history_days": 365}
        return view["found"]

    assert found("<b>") == found("DEMO-1") == "nothing"
    _job(service, 0)
    assert found("DEMO-1") == "not_saved"
    # An empty row.
    task_history.save(service.context, "DEMO-1", [], [])
    assert found("DEMO-1") == "not_in_provider"


def test_the_path_appears_when_it_is_saved(service) -> None:
    _job(service, 0)
    reader = ui._Reader("DEMO-1", None)
    assert reader.read(START)["found"] == "not_saved"
    _save(service, (0, READY, "Anna"))
    view = reader.read(START)
    assert (view["found"], len(view["rows"])) == ("path", 1)


def test_the_age_of_the_last_check(service) -> None:
    assert ui._check(START) == {"checked_at": "", "check_age": ""}
    task_history.set_last_check(service.context, _at(0))
    ages = [ui._check(START + timedelta(minutes=minute))["check_age"]
            for minute in (0, 1.5, 4.9, 5)]
    assert ages == ["1 min ago", "1 min ago", "4 min ago", ""]


@pytest.mark.parametrize("seconds, text", [
    (0, "0 min"), (59, "< 1 min"), (60, "1 min"), (3600, "1 h"),
    (3 * 3600 + 300, "3 h 5 min"), (86400 + 300, "1 d"),
    (2 * 86400 + 3 * 3600 + 300, "2 d 3 h")])
def test_duration(seconds, text) -> None:
    assert ui._duration(seconds) == text


class _State(SimpleNamespace):
    """What ``follow`` uses of a Reflex state."""

    def __init__(self, path="/task-history/", key="DEMO-1") -> None:
        super().__init__(
            _watch=0, key="", is_read=False, found="nothing", open="step-1",
            returns_only=True, earlier_rows=0, checked_at="", check_age="",
            provider="", url="", head=None, numbers=None, columns=[], rows=[],
            returns=[], subtasks=[], details=ui.Details(),
            router=SimpleNamespace(
                url=SimpleNamespace(path=path, query_parameters={"key": key}),
                session=SimpleNamespace(client_token="tab")))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error) -> None:
        pass


def _follow(state: _State, between) -> int:
    """Run the loop until it ends. ``between`` runs in each wait time."""
    waits = 0

    async def sleep(_seconds) -> None:
        nonlocal waits
        waits += 1
        assert waits < 5, "The loop does not end"
        between(state, tabs)

    tabs = {"tab": "sid"}
    with patch.object(app, "_event_namespace",
                      SimpleNamespace(token_to_sid=tabs)), \
            patch("codee.task_history_ui.asyncio.sleep", sleep):
        asyncio.run(ui.TaskHistoryState.follow.fn(state))
    return waits


def _close_tab(state, tabs) -> None:
    tabs.clear()


def _leave(state, tabs) -> None:
    state.router.url.path = "/"


def _open_again(state, tabs) -> None:
    state._watch += 1


@pytest.mark.parametrize("end", [_close_tab, _leave, _open_again])
def test_the_loop_ends_with_the_visit(service, end) -> None:
    _save(service, (0, READY, "Anna"))
    state = _State()
    assert _follow(state, end) == 1
    assert (state.key, state.found, len(state.rows)) == ("DEMO-1", "path", 1)
    # They were for the task before.
    assert (state.open, state.returns_only) == ("", False)


def test_the_details_of_the_open_step_are_read(service) -> None:
    _save(service, (0, READY, "Anna"), comments=[_comment(1, "Anna", "Hello")])
    state = _State()
    state.is_read, state.found, state.open = True, "path", "step-0"
    _follow(state, _close_tab)
    assert (state.open, state.details.id) == ("step-0", "step-0")
    assert state.details.comments[0].body == "**Hello**"


def test_a_failed_read_does_not_end_the_loop(service) -> None:
    _save(service, (0, READY, "Anna"))
    state = _State()
    read = Mock(side_effect=[OSError("locked"), {"key": "DEMO-1"}, {}])

    def close_after_two(state, tabs) -> None:
        if read.call_count == 2:
            tabs.clear()

    with patch.object(ui._Reader, "read", read):
        assert _follow(state, close_after_two) == 2
    assert state.key == "DEMO-1"


def test_one_detail_is_open_at_a_time() -> None:
    state = SimpleNamespace(open="")
    for entry, is_open in (("step-1", "step-1"), ("line-2", "line-2"),
                           ("line-2", "")):
        reads = ui.TaskHistoryState.toggle.fn(state, entry)
        assert (state.open, bool(reads)) == (is_open, bool(is_open))


@pytest.mark.parametrize("text, address", [
    (" demo - 128\t", "/task-history?key=DEMO-128"),
    ("4312", "/task-history?key=4312"), ("a&b", "/task-history?key=A%26B"),
    ("  ", None)])
def test_a_key_that_a_person_wrote(text, address) -> None:
    with patch("codee.task_history_ui.rx.redirect", lambda path: path):
        assert ui.TaskHistoryState.open_task.fn(None, {"key": text}) == address
