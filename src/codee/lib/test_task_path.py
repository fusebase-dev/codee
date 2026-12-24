from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from codee_tasks_abstract.history import TaskComment, TaskHistory, TaskMove

from codee.lib.task_history import SavedPath, TaskRun
from codee.lib.task_path import Workflow, build_path

PLAN, ASK, CHECK, READY, WORK, REVIEW, QA, HUMAN, DONE = ORDER = (
    "Decomposition needed", "Clarification needed", "Dev Check",
    "Ready for development", "In progress", "CR needed", "Ready for QA",
    "Human review", "Done")
WORKFLOW = Workflow(ORDER, frozenset({PLAN, READY, WORK, REVIEW, QA}),
                    frozenset({DONE}))
ANNA, MARK, CODEE = "Anna Lee", "Mark Stone", "Codee"
START = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def _at(minute: float) -> str:
    return (START + timedelta(minutes=minute)).isoformat()


def _moves(*moves) -> list[TaskMove]:
    """Each move is ``(minute, status, author)``."""
    return [TaskMove(_at(minute), status, author, author == CODEE)
            for minute, status, author in moves]


def _comments(*comments) -> list[TaskComment]:
    """Each comment is ``(minute, author, text)``. The text is also the id."""
    return [TaskComment(text, _at(minute), author, author == CODEE, text, "")
            for minute, author, text in comments]


def _run(start, end=None, status="succeeded", answer="", skill="developer"):
    """A run in progress has no end and no id, as in the database."""
    if end is None:
        return TaskRun(None, skill, "session", "running", _at(start), None, "")
    return TaskRun(int(start), skill, "session", status, _at(start), _at(end),
                   answer)


def _subtask(key, moves) -> TaskHistory:
    return TaskHistory(key, "DEMO-1", "Calendar", f"Title of {key}", "Sub-task",
                       moves[-1].to_status, moves[-1].at, moves)


def _path(moves, comments=(), runs=(), parent_runs=(), subtasks=(), now=10_000,
          workflow=WORKFLOW):
    task = TaskHistory("DEMO-1", "", "", "Calendar", "Story",
                       moves[-1].to_status, moves[-1].at, moves, list(comments))
    saved = SavedPath(task, list(runs), list(parent_runs), "", list(subtasks))
    return build_path(saved, workflow, START + timedelta(minutes=now))


def _visit(*statuses, workflow=WORKFLOW):
    """A path with one move each hour, all by a person."""
    return _path(_moves(*((n * 60, status, ANNA)
                          for n, status in enumerate(statuses))),
                 workflow=workflow)


def _story(**changes):
    """The story of the mockup: 7 returns, one for each kind of reason."""
    data = dict(
        moves=_moves(
            (0, PLAN, ANNA), (20, ASK, CODEE), (160, PLAN, ANNA),
            (175, ASK, CODEE), (210, PLAN, ANNA), (235, CHECK, CODEE),
            (370, PLAN, MARK), (382, CHECK, CODEE), (1425, READY, MARK),
            (1427, WORK, CODEE), (1615, REVIEW, CODEE), (1630, WORK, CODEE),
            (1676, REVIEW, CODEE), (1686, WORK, CODEE), (1710, REVIEW, CODEE),
            (1721, QA, CODEE), (1760, READY, CODEE), (1762, WORK, CODEE),
            (1793, REVIEW, CODEE), (1801, QA, CODEE), (1827, HUMAN, CODEE),
            (2895, READY, MARK), (2897, WORK, CODEE), (2919, REVIEW, CODEE),
            (2925, QA, CODEE)),
        comments=_comments(
            (19, CODEE, "4 questions"), (159, ANNA, "4 answers"),
            (174, CODEE, "1 question"), (209, ANNA, "1 answer"),
            (234, CODEE, "The plan is ready"), (369, MARK, "Merge 2 and 3"),
            (381, CODEE, "Merged"), (1424, MARK, "Approved"),
            (1629, CODEE, "2 findings"), (1759, CODEE, "1 of 6 failed"),
            (1826, CODEE, "QA passed")),
        runs=[_run(1, 20), _run(161, 175), _run(211, 235), _run(371, 382),
              _run(1426, 1480), _run(1482, 1484, "failed"), _run(1485, 1615),
              _run(1616, 1630), _run(1631, 1676),
              _run(1677, 1686, answer="**DEMO-3** needs `one` change."),
              _run(1687, 1710), _run(1711, 1721), _run(1722, 1760),
              _run(1761, 1793), _run(1794, 1801), _run(1802, 1827),
              _run(2896, 2919), _run(2920, 2925), _run(2926)],
        subtasks=[
            _subtask("DEMO-2", _moves(
                (380, READY, CODEE), (1450, WORK, CODEE), (1600, REVIEW, CODEE),
                (1685, WORK, CODEE), (1709, REVIEW, CODEE))),
            _subtask("DEMO-9", _moves((2892, READY, MARK)))],
        now=2945)
    return _path(**{**data, **changes})


def test_the_story_of_the_mockup():
    path = _story()

    assert (len(path.steps), len(path.rows), len(path.returns)) == (25, 8, 7)
    assert [step.reason.kind for step in path.returns] == [
        "comment", "comment", "comment", "comment", "answer", "comment",
        "subtasks"]
    assert [step.reason.text for step in path.returns] == [
        "4 answers", "1 answer", "Merge 2 and 3", "2 findings",
        "DEMO-3 needs one change.", "1 of 6 failed",
        "No comment. DEMO-9 Title of DEMO-9: added by Mark Stone."]
    assert path.returns[3].reason.comment_id == "2 findings"
    assert path.returns[4].reason.run_id == 1677
    assert [column.status for column in path.columns] == list(ORDER[:-1])
    assert {step.status for step in path.steps if step.waits} == {
        ASK, CHECK, HUMAN}


def test_the_numbers_of_the_page():
    path = _story()

    assert path.returned_from == [
        (ASK, 2), (CHECK, 1), (REVIEW, 2), (QA, 1), (HUMAN, 1)]
    assert not path.is_done
    assert path.seconds == 2945 * 60
    assert path.waited_seconds == sum(
        step.seconds for step in path.steps
        if step.status in (ASK, CHECK, HUMAN))
    assert (len(path.runs), path.failed_runs) == (19, 1)
    # The run in progress counts until now.
    assert path.work_seconds - _story(now=2944).work_seconds == 60
    asked = path.columns[1]
    assert (asked.visits, asked.seconds) == (2, (140 + 35) * 60)
    assert [(s.key, s.returns) for s in path.subtasks] == [
        ("DEMO-2", 1), ("DEMO-9", 0)]


def test_which_subtasks_wait_for_a_person():
    """The runs of the story are the work on its subtasks."""
    path = _path(
        _moves((0, WORK, CODEE)), runs=[_run(60, 100)], now=100, subtasks=[
            _subtask("DEMO-2", _moves((0, HUMAN, CODEE))),
            _subtask("DEMO-3", _moves((70, HUMAN, CODEE))),
            _subtask("DEMO-4", _moves((0, REVIEW, CODEE))),
            _subtask("DEMO-5", _moves((0, "Blocked", CODEE))),
            _subtask("DEMO-6", _moves((0, "Cancelled", ANNA)))])

    assert [(s.key, s.waits, s.is_done) for s in path.subtasks] == [
        ("DEMO-2", True, False), ("DEMO-3", False, False),
        ("DEMO-4", False, False), ("DEMO-5", False, False),
        ("DEMO-6", False, True)]


def test_a_task_that_was_never_returned_has_one_row():
    path = _visit(READY, WORK, REVIEW, QA, HUMAN, DONE)

    assert path.returns == []
    assert [len(row.steps) for row in path.rows] == [6]
    assert path.is_done
    # The time ends with the move to Done.
    assert path.seconds == 5 * 3600
    assert not path.steps[-1].waits


def test_a_long_history_with_returns_and_blocked():
    statuses = [READY]
    for number in range(60):
        statuses += [WORK, REVIEW, *([QA] if number % 2 else []), READY]
        if number == 55:
            statuses += ["Blocked"]
    path = _visit(*statuses)

    assert len(path.returns) == 60
    assert sum(row.start is not None and row.start.is_blocked
               for row in path.rows) == 1
    assert all(step.reason.text == "No comment was written for this return."
               for step in path.returns)
    columns = [column.status for column in path.columns]
    for row in path.rows:
        places = [columns.index(step.status) for step in row.steps]
        assert places == sorted(set(places))


def test_to_enter_or_leave_blocked_is_not_a_return():
    path = _visit("New", "Active", "Blocked", "Active", "New")
    assert [step.is_return for step in path.steps] == [
        False, False, False, False, True]
    assert [column.status for column in path.columns] == ["New", "Active"]

    # Also when the graph knows Blocked, and the task goes back after it.
    workflow = Workflow((READY, "Blocked", REVIEW))
    path = _visit(READY, REVIEW, "BLOCKED", READY, REVIEW, workflow=workflow)
    assert path.returns == []
    assert [(row.start and row.start.status, [s.status for s in row.steps])
            for row in path.rows] == [
        (None, [READY, REVIEW]), ("BLOCKED", [READY, REVIEW])]
    assert not path.steps[2].waits


def test_an_unknown_status_goes_after_the_one_before_it():
    path = _visit(PLAN, "Ask the owner", PLAN, CHECK)

    assert [column.status for column in path.columns] == [
        PLAN, "Ask the owner", CHECK]
    assert [step.position for step in path.returns] == [2]


def test_upper_and_lower_case_do_not_matter():
    path = _visit("READY for Development", "in progress", "cr Needed",
                  "In Progress", "done")

    assert [(column.status, column.visits) for column in path.columns] == [
        ("READY for Development", 1), ("In Progress", 2), ("cr Needed", 1),
        ("done", 1)]
    assert path.returned_from == [("cr Needed", 1)]
    assert path.is_done
    assert not any(step.waits for step in path.steps)


def test_no_graph_uses_the_order_of_the_first_visits():
    path = _visit("B", "A", "C", "A", workflow=Workflow())

    assert [column.status for column in path.columns] == ["B", "A", "C"]
    assert [step.position for step in path.returns] == [3]


def test_a_move_into_the_same_status_is_one_step():
    path = _visit(READY, WORK, WORK, REVIEW)

    assert [(step.status, step.seconds) for step in path.steps[:2]] == [
        (READY, 3600), (WORK, 7200)]


def test_a_cancelled_task_does_not_wait():
    # The graph does not know this status.
    path = _visit(READY, "Cancelled")

    assert path.is_done
    assert path.waited_seconds == 0


@pytest.mark.parametrize("comments, text", [
    # The last comment of the mover, also if another person wrote later.
    ([(70, MARK, "first"), (80, MARK, "last"), (90, ANNA, "other")], "last"),
    # The mover writes it up to 5 minutes after the move.
    ([(70, MARK, "before"), (124, MARK, "after")], "after"),
    ([(126, MARK, "too late")], "No comment was written for this return."),
    # Any other comment of this step, but not one from after the move.
    ([(80, ANNA, "other"), (121, ANNA, "later")], "other"),
    # Codee wrote these for its own move to Human review.
    ([(59, CODEE, "QA passed")], "No comment was written for this return."),
    ([(61, CODEE, "QA passed")], "No comment was written for this return."),
    ([(66, CODEE, "One more problem")], "One more problem"),
])
def test_the_reason_of_a_person(comments, text):
    path = _path(_moves((0, QA, ANNA), (60, HUMAN, CODEE), (120, READY, MARK)),
                 _comments(*comments))

    assert path.returns[0].reason.text == text


def test_the_comment_of_a_move_is_shown_with_the_next_step():
    path = _path(
        _moves((0, QA, ANNA), (60, READY, CODEE), (70, QA, CODEE),
               (80, READY, CODEE)),
        _comments((40, CODEE, "old"), (59, CODEE, "failed"),
                  (75, ANNA, "in the step")))

    assert [step.arrival and step.arrival.id for step in path.steps] == [
        None, "failed", None, None]
    assert [[c.id for c in step.comments] for step in path.steps] == [
        ["old", "failed"], [], ["in the step"], []]
    # It explains the first return and never the next one.
    assert [step.reason.text for step in path.returns] == [
        "failed", "in the step"]


def test_one_comment_explains_one_return():
    path = _path(
        _moves((0, HUMAN, ANNA), (10, READY, MARK), (11, HUMAN, CODEE),
               (13, READY, MARK)),
        _comments((12, MARK, "Use the table")))

    assert [step.reason.kind for step in path.returns] == ["comment", "none"]


def test_a_comment_after_the_next_own_move_is_not_the_reason():
    # The reviewer and the developer have the same account.
    path = _path(
        _moves((0, REVIEW, CODEE), (10, READY, CODEE), (11, WORK, CODEE)),
        _comments((9, CODEE, "2 findings"), (12, CODEE, "I start")))

    assert path.returns[0].reason.text == "2 findings"


def test_the_answer_explains_only_a_move_of_codee():
    runs = [_run(1, 11, answer="Changes\n\nneeded")]

    by_codee = _path(_moves((0, REVIEW, ANNA), (10, WORK, CODEE)), runs=runs)
    by_person = _path(_moves((0, REVIEW, ANNA), (10, WORK, MARK)), runs=runs)

    assert by_codee.returns[0].reason.text == "Changes needed"
    assert by_person.returns[0].reason.kind == "none"


def test_the_reason_of_blocked():
    path = _path(
        _moves((0, WORK, ANNA), (60, "Blocked", CODEE), (300, WORK, MARK),
               (400, "Blocked", MARK)),
        _comments((59, CODEE, "I need an account"),
                  (299, MARK, "The account is ready")))

    assert [step.reason and step.reason.text for step in path.steps] == [
        None, "I need an account", None, "No comment was written for this step."]


def test_azure_devops_the_runs_say_who_moved_it():
    def unknown(entries):
        return [type(e)(**{**vars(e), "author": ANNA, "is_codee": None})
                for e in entries]

    path = _path(
        unknown(_moves((0, READY, ANNA), (10, WORK, ANNA), (30, REVIEW, ANNA),
                       (50, WORK, ANNA), (70, REVIEW, ANNA))),
        unknown(_comments((29, ANNA, "by the agent"), (49, ANNA, "by Anna"))),
        runs=[_run(9, 31), _run(69)], parent_runs=[_run(5, 8)], now=80)

    # The last run is still active.
    assert [(step.author, step.by_codee) for step in path.steps] == [
        (ANNA, False), (CODEE, True), (CODEE, True), (ANNA, False),
        (CODEE, True)]
    assert path.steps[2].arrival.author == CODEE
    assert path.returns[0].reason.text == "by Anna"


def test_a_run_is_in_each_step_in_which_it_worked():
    path = _path(
        _moves((0, READY, ANNA), (10, WORK, CODEE), (40, REVIEW, CODEE)),
        runs=[_run(9, 40), _run(41, 42, "failed"), _run(43, 43)])

    # The last one has no duration: old runs do not know their end.
    assert [[run.id for run in step.runs] for step in path.steps] == [
        [9], [9], [41, 43]]
    assert [step.failed_runs for step in path.steps] == [0, 0, 1]


def test_a_subtask_has_the_runs_of_its_story_during_its_steps():
    path = _path(
        _moves((100, READY, CODEE), (200, WORK, CODEE), (300, DONE, MARK)),
        runs=[_run(210, 220)],
        parent_runs=[_run(50, 60), _run(90, 101), _run(199, 250),
                     _run(310, 320), _run(330)])

    assert [run.id for run in path.runs] == [90, 199, 210]
    assert [[run.id for run in step.runs] for step in path.steps] == [
        [90, 199], [199, 210], []]
    assert not path.steps[-1].live


def test_the_current_step_is_live_while_an_agent_works():
    moves = _moves((0, READY, ANNA), (10, WORK, CODEE))

    assert [s.live for s in _path(moves, runs=[_run(9)]).steps] == [False, True]
    assert not _path(moves, runs=[_run(9, 11)]).steps[-1].live
    assert _path(moves, parent_runs=[_run(9)]).steps[-1].live


@pytest.mark.parametrize("status", [HUMAN, "Blocked"])
def test_a_subtask_that_waits_is_not_live_when_its_story_works(status):
    path = _path(_moves((0, WORK, ANNA), (10, status, CODEE)),
                 parent_runs=[_run(900)], now=1000)

    assert not path.steps[-1].live


def test_a_status_that_a_skill_passes_through_does_not_wait():
    moves = _moves((0, READY, ANNA), (1, HUMAN, CODEE), (3, REVIEW, CODEE))
    workflow = replace(WORKFLOW, automatic=frozenset({HUMAN}))

    assert _path(moves, now=3).waited_seconds == 120
    assert _path(moves, now=3, workflow=workflow).waited_seconds == 0


def test_a_status_without_a_skill_waits_only_if_no_agent_works_there():
    moves = _moves((0, "Testing", ANNA), (100, REVIEW, CODEE))

    assert _path(moves, runs=[_run(60, 100)]).steps[0].waits
    # Two runs at the same time count once.
    assert _path(moves, runs=[_run(60, 100), _run(60, 100)]).steps[0].waits
    assert not _path(moves, runs=[_run(40, 100)]).steps[0].waits


def test_thousands_of_runs_in_one_step():
    runs = [_run(11 + n, 11.5 + n, "failed" if n % 100 == 0 else "succeeded")
            for n in range(12_000)]

    path = _path(_moves((0, READY, ANNA), (10, REVIEW, CODEE),
                        (12_100, READY, MARK)), runs=runs, now=12_200)

    assert [len(step.runs) for step in path.steps] == [0, 12_000, 0]
    assert path.steps[1].failed_runs == 120
    assert path.work_seconds == 12_000 * 30


def test_the_price_of_a_run_counts_once_in_the_step_where_it_started():
    def priced(start, end, cost):
        return replace(_run(start, end), cost_usd=cost)

    path = _path(
        _moves((0, WORK, ANNA), (60, REVIEW, CODEE), (90, WORK, CODEE)),
        # The first run goes on into CR needed, the third has no price.
        runs=[priced(1, 70, 2.5), priced(80, 85, 0.25), _run(91, 95), _run(96)],
        now=120)

    assert [step.cost_usd for step in path.steps] == [2.5, 0.25, 0]
    assert {column.status: column.cost_usd for column in path.columns} == {
        WORK: 2.5, REVIEW: 0.25}
    # The run in progress has no price yet, and that is no gap.
    assert (path.cost_usd, path.unpriced_runs) == (2.75, 1)
