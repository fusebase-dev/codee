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
        task_url=lambda: lambda key: f"https://jira.example/{key}",
        task_workflow=Mock(return_value=Workflow(
            ORDER, frozenset({READY, WORK}), frozenset({DONE}))))
    with patch.object(ui, "_service", service), \
            patch("requests.sessions.Session.request",
                  side_effect=AssertionError("The page asks the provider")):
        yield service


def _save(service, *moves, key="DEMO-1", parent="", comments=()) -> None:
    """Each move is ``(minute, status, author)``."""
    task = TaskHistory(
        key, parent, "Calendar" if parent else "", "Share", "Story",
        moves[-1][1], _at(moves[-1][0]),
        [TaskMove(_at(minute), status, author, author == "Codee")
         for minute, status, author in moves], list(comments))
    task_history.save(service.context, key, [key], [task])


def _run(service, start: float, end: float, status="succeeded") -> None:
    with get_db_connection(service.context) as conn:
        conn.execute(
            "INSERT INTO runs (skill_name, trigger_type, session_id, status,"
            " started_at, ended_at, message) VALUES ('dev', 'issue', 's', ?, ?,"
            " ?, '/dev DEMO-1')", (status, _at(start), _at(end)))


def _read(key="DEMO-1", minute: float = 1000, earlier=None) -> dict:
    return ui._Reader(key, earlier).read(START + timedelta(minutes=minute))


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


def test_a_task_that_is_not_saved(service) -> None:
    assert _read("<b>") == {"key": "<b>", "is_saved": False}
    # The provider does not have it: an empty row.
    task_history.save(service.context, "DEMO-9", [], [])
    assert _read("DEMO-9") == {"key": "DEMO-9", "is_saved": False}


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
            _watch=0, key="", is_read=False, is_saved=False, open="step-1",
            earlier_rows=0, checked_at="", check_age="", provider="", url="",
            head=None, numbers=None, columns=[], rows=[],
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
    assert (state.key, state.is_saved, len(state.rows)) == ("DEMO-1", True, 1)
    assert state.open == ""  # it was open for the task before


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
        ui.TaskHistoryState.toggle.fn(state, entry)
        assert state.open == is_open
