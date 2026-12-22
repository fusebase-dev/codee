import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext
from codee_tasks_abstract.history import (ChangedTask, TaskComment, TaskHistory,
                                          TaskMove)

from codee.lib import runs_db, task_history


@pytest.fixture
def ctx(tmp_path):
    return CodeeMainContext(data_dir=tmp_path)


def _at(minute: int) -> str:
    return f"2026-12-10T09:{minute:02}:00+00:00"


def _task(key="DEMO-1", parent_key="", updated=_at(9), **changes) -> TaskHistory:
    task = TaskHistory(
        key=key, parent_key=parent_key,
        parent_title="Invoices" if parent_key else "", title=f"Title of {key}",
        type="Task", status="Review", updated=updated,
        moves=[TaskMove(_at(0), "Ready", "Anna", False),
               TaskMove(_at(5), "Review", "Codee", True)],
        comments=[TaskComment("10", _at(1), "Anna", False, "Start", "**Start**"),
                  TaskComment("11", _at(4), "Codee", True, "Done", "Done.")])
    return replace(task, **changes)


def _save(ctx, *tasks: TaskHistory) -> None:
    """Save the first task, with the others as its subtasks."""
    task_history.save(ctx, tasks[0].key, [t.key for t in tasks], tasks)


def _run(ctx, key="DEMO-1", minute=1, trigger_type="issue", message=None):
    runs_db.record_run("developer", trigger_type, f"session-{minute}",
                       "succeeded", started_at=_at(minute),
                       ended_at=_at(minute + 1),
                       message=message or f"/developer {key}",
                       response="A long answer", main_context=ctx)


def _rows(ctx) -> dict[str, list]:
    with closing(get_db_connection(ctx)) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
                for table in ("task_history", "task_moves", "task_comments")}


def test_a_saved_task_is_read_back(ctx):
    task = _task()
    _save(ctx, task, _task("DEMO-10", "DEMO-1"), _task("DEMO-9", "DEMO-1"))

    path = task_history.read_path(ctx, "DEMO-1")

    # The long texts are read only when a person opens a step.
    assert path.task == replace(
        task, comments=[replace(c, body="") for c in task.comments])
    assert [s.key for s in path.subtasks] == ["DEMO-9", "DEMO-10"]
    assert path.subtasks[0] == replace(_task("DEMO-9", "DEMO-1"), comments=[])
    assert task_history.read_path(ctx, "DEMO-2") is None


def test_a_subtask_knows_the_type_of_its_saved_parent(ctx):
    _save(ctx, _task(type="Story"), _task("DEMO-2", "DEMO-1"))
    _save(ctx, _task("DEMO-3", "DEMO-99"))

    assert [task_history.read_path(ctx, key).parent_type
            for key in ("DEMO-1", "DEMO-2", "DEMO-3")] == ["", "Story", ""]


def test_an_unknown_author_stays_unknown(ctx):
    _save(ctx, _task(moves=[TaskMove(_at(0), "New", "Anna", None)],
                     comments=[TaskComment("1", _at(1), "Anna", None, "a", "a")]))

    task = task_history.read_path(ctx, "DEMO-1").task

    assert task.moves[0].is_codee is None
    assert task.comments[0].is_codee is None


def test_two_saves_of_the_same_data_give_the_same_rows(ctx):
    tasks = (_task(), _task("DEMO-2", "DEMO-1"))
    _save(ctx, *tasks)
    before = _rows(ctx)

    _save(ctx, *tasks)

    assert _rows(ctx) == before


def test_a_save_replaces_edited_and_removes_deleted_comments(ctx):
    _save(ctx, _task())
    edited = TaskComment("10", _at(1), "Anna", False, "Wait", "Wait, please")

    _save(ctx, _task(updated=_at(10), comments=[edited]))

    assert task_history.read_step(
        ctx, "DEMO-1", ["10", "11"], []).comments == [edited]


def test_a_save_keeps_unchanged_and_removes_missing_subtasks(ctx):
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"), _task("DEMO-3", "DEMO-1"))

    task_history.save(ctx, "DEMO-1", ["DEMO-1", "DEMO-2"],
                      [_task(updated=_at(10))])

    assert task_history.saved_versions(ctx, "DEMO-1") == {
        "DEMO-1": _at(10), "DEMO-2": _at(9)}
    assert {row[0] for row in _rows(ctx)["task_moves"]} == {"DEMO-1", "DEMO-2"}
    assert {row[0] for row in _rows(ctx)["task_comments"]} == {"DEMO-1", "DEMO-2"}


def test_a_subtask_that_moved_to_another_story_stays_there(ctx):
    _save(ctx, _task(), _task("DEMO-3", "DEMO-1"))
    _save(ctx, _task("DEMO-2"), _task("DEMO-3", "DEMO-2"))

    task_history.save(ctx, "DEMO-1", ["DEMO-1"], [])

    assert task_history.read_path(ctx, "DEMO-1").subtasks == []
    assert [s.key for s in task_history.read_path(ctx, "DEMO-2").subtasks] == [
        "DEMO-3"]


# The provider can also answer with a different task (a moved task).
@pytest.mark.parametrize("answer", [[], [_task("OTHER-7")]])
def test_a_task_that_the_provider_does_not_have(ctx, answer):
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    _run(ctx, "DEMO-5")
    before = _rows(ctx)
    keys = [task.key for task in answer]
    assert task_history.unsaved_tasks(ctx) == ["DEMO-5"]

    task_history.save(ctx, "DEMO-1", keys, answer)
    assert _rows(ctx) == before  # the saved copy stays

    task_history.save(ctx, "DEMO-5", keys, answer)
    path = task_history.read_path(ctx, "DEMO-5")
    assert (path.task.updated, path.task.moves) == ("", [])
    assert task_history.unsaved_tasks(ctx) == []
    assert task_history.read_path(ctx, "OTHER-7") is None


def test_an_error_in_a_save_leaves_the_old_data(ctx):
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    before = _rows(ctx)
    broken = _task(updated=_at(11), title=None)

    with pytest.raises(sqlite3.IntegrityError):
        # DEMO-2 is removed and DEMO-3 is written before the error.
        task_history.save(ctx, "DEMO-1", ["DEMO-1", "DEMO-3"],
                          [_task("DEMO-3", "DEMO-1"), broken])

    assert _rows(ctx) == before


def test_the_page_reads_while_the_executor_saves(ctx):
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    _run(ctx)
    before = task_history.read_path(ctx, "DEMO-1")
    seen = []

    def changed():
        yield _task(updated=_at(10), title="New title")
        seen.append(task_history.read_path(ctx, "DEMO-1"))  # in the transaction

    task_history.save(ctx, "DEMO-1", ["DEMO-1"], changed())

    assert seen == [before]
    assert task_history.read_path(ctx, "DEMO-1").task.title == "New title"


def test_tasks_to_save(ctx):
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    _save(ctx, _task("DEMO-5", "DEMO-4"))  # its story is not saved

    def to_save(*changed):
        return task_history.tasks_to_save(
            ctx, [ChangedTask(*task) for task in changed])

    assert to_save(("DEMO-1", "", _at(10))) == ["DEMO-1"]
    assert to_save(("DEMO-2", "DEMO-1", _at(10)),
                   ("DEMO-3", "DEMO-1", _at(10))) == ["DEMO-1"]  # 3 is new
    assert to_save(("DEMO-5", "DEMO-4", _at(10))) == ["DEMO-5"]
    assert to_save(("DEMO-1", "", _at(9)), ("DEMO-2", "DEMO-1", _at(9))) == []
    assert to_save(("DEMO-8", "", _at(10)), ("DEMO-9", "DEMO-8", _at(10))) == []


def test_a_run_in_progress_becomes_one_finished_run(ctx):
    # The last one is a chat with the message of a task run.
    for message in ("/daily-report", "DEMO-1", "Please look at DEMO-1",
                    "/developer DEMO-11", "/developer DEMO-1"):
        runs_db.start_job("other", message, main_context=ctx)
    job_id = runs_db.start_job("session-1", "/developer DEMO-1", _at(1),
                               task_key="DEMO-1", main_context=ctx)
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    running = task_history.TaskRun(None, "developer", "session-1", "running",
                                   _at(1), None, "")
    assert task_history.read_path(ctx, "DEMO-1").runs == [running]
    assert task_history.read_path(ctx, "DEMO-2").runs == []
    assert task_history.read_path(ctx, "DEMO-2").parent_runs == [running]

    runs_db.finish_job(job_id, main_context=ctx)
    _run(ctx)

    finished = replace(running, id=1, status="succeeded", ended_at=_at(2))
    assert task_history.read_path(ctx, "DEMO-1").runs == [finished]
    assert task_history.task_runs(ctx, "DEMO-1") == [finished]


def test_only_a_run_active_at_a_move_has_its_answer(ctx):
    # The moves of the saved task are at minutes 0 and 5.
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    for minute in (1, 4, 5, 6):
        _run(ctx, minute=minute)

    path = task_history.read_path(ctx, "DEMO-1")

    assert [(run.started_at, run.answer) for run in path.runs] == [
        (_at(1), ""), (_at(4), "A long answer"), (_at(5), "A long answer"),
        (_at(6), "")]
    # The moves of the subtask decide for the runs of its parent.
    assert [run.answer for run in task_history.read_path(
        ctx, "DEMO-2").parent_runs] == ["", "A long answer", "A long answer", ""]


def test_the_details_of_a_step(ctx):
    _save(ctx, _task(), _task("DEMO-2", "DEMO-1"))
    _run(ctx, minute=1)
    _run(ctx, minute=3)

    details = task_history.read_step(ctx, "DEMO-1", ["10"], [2])

    assert [(c.id, c.body) for c in details.comments] == [("10", "**Start**")]
    assert [(r["id"], r["response"]) for r in details.runs] == [
        (2, "A long answer")]
    assert task_history.read_step(
        ctx, "DEMO-1", [], []) == task_history.StepDetails([], [])


def test_unsaved_tasks_newest_run_first(ctx):
    _run(ctx, "DEMO-1", minute=1)
    _run(ctx, "DEMO-2", minute=2)
    _run(ctx, "DEMO-3", minute=3)
    _run(ctx, "DEMO-1", minute=4)
    _run(ctx, minute=5, trigger_type="cron", message="/report DEMO-7")
    _run(ctx, minute=6, message="Read the skill file and work on DEMO-8")
    _save(ctx, _task("DEMO-2"))

    assert task_history.unsaved_tasks(ctx) == ["DEMO-1", "DEMO-3"]


def test_last_check(ctx):
    assert task_history.last_check(ctx) is None
    task_history.set_last_check(ctx, _at(1))
    task_history.set_last_check(ctx, _at(2))
    assert task_history.last_check(ctx) == _at(2)


# A read of the rows of ``runs`` takes seconds on a big database.
def test_the_runs_are_read_only_from_the_indexes(ctx):
    task_history.init(ctx)
    statements = []
    with closing(get_db_connection(ctx)) as conn:
        conn.set_trace_callback(statements.append)
        task_history._runs(conn, "DEMO-1")
        task_history._old_groups(conn, 30)
        conn.set_trace_callback(None)
        plans = [" ".join(row[3] for row in conn.execute(
                     f"EXPLAIN QUERY PLAN {statement}", ("x",) * statement.count("?")))
                 for statement in statements]
        other = " ".join(row[3] for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM runs"
            " WHERE trigger_type <> 'issue' AND started_at < ?", ("x",)))
    assert "runs USING COVERING INDEX idx_runs_task_path_cost" in plans[0]
    assert "SCAN runs USING COVERING INDEX idx_runs_task_path_cost" in plans[2]
    assert "runs USING INDEX idx_runs_not_task" in other


def test_a_database_of_the_version_before_gets_the_tables(ctx):
    _run(ctx, minute=1)  # makes only the tables of runs_db

    assert [run.id for run in task_history.task_runs(ctx, "DEMO-1")] == [1]
    _run(ctx, minute=3)  # runs_db knows nothing of the new index
    assert [run.id for run in task_history.task_runs(ctx, "DEMO-1")] == [1, 2]


def test_the_price_of_a_run_is_read_back(ctx):
    runs_db.record_run("developer", "issue", "s", "succeeded",
                       started_at=_at(1), message="/developer DEMO-1",
                       cost_usd=1.25, main_context=ctx)
    _run(ctx, minute=3)

    assert [run.cost_usd for run in task_history.task_runs(ctx, "DEMO-1")] == [
        1.25, None]


# ------------------------------------------------- deletion of old history


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _old_run(ctx, key="DEMO-1", days=400, trigger_type="issue"):
    runs_db.record_run("developer", trigger_type, "s", "succeeded",
                       started_at=_days_ago(days), message=f"/developer {key}",
                       main_context=ctx)


def _run_keys(ctx) -> list[str]:
    with closing(get_db_connection(ctx)) as conn:
        return sorted(f"{trigger} {message.split()[1]}" for trigger, message
                      in conn.execute("SELECT trigger_type, message FROM runs"))


def _saved_keys(ctx) -> list[str]:
    with closing(get_db_connection(ctx)) as conn:
        return sorted(key for (key,) in conn.execute(
            "SELECT key FROM task_history"))


def _delete_all(ctx, days=365) -> None:
    while task_history.delete_old(ctx, days):
        pass


def test_an_old_story_goes_with_its_subtasks_and_all_runs(ctx):
    _save(ctx, _task("DEMO-1", updated=_days_ago(400)),
          _task("DEMO-2", "DEMO-1", updated=_days_ago(500)))
    _old_run(ctx, "DEMO-1", 400)
    _old_run(ctx, "DEMO-2", 600)
    _save(ctx, _task("DEMO-3", updated=_days_ago(1)))
    # An old run of a task that stays, and old runs of no task.
    _old_run(ctx, "DEMO-3", 400)
    _old_run(ctx, "cron", 400, trigger_type="cron")
    _old_run(ctx, "cron", 1, trigger_type="cron")
    _old_run(ctx, "DEMO-4", 400)

    # The question gives the numbers of the rows that go.
    assert task_history.old_history(ctx, 365) == (4, 2)
    _delete_all(ctx)

    assert _saved_keys(ctx) == ["DEMO-3"]
    assert _rows(ctx)["task_moves"][0][0] == "DEMO-3"
    assert _run_keys(ctx) == ["cron cron", "issue DEMO-3"]
    # Nothing comes back by itself.
    assert task_history.unsaved_tasks(ctx) == []
    assert task_history.old_history(ctx, 365) == (0, 0)
    assert runs_db.counts(ctx)["total"] == 6


def test_an_old_story_with_one_new_comment_stays_complete(ctx):
    _save(ctx, _task("DEMO-1", updated=_days_ago(400)),
          _task("DEMO-2", "DEMO-1", updated=_days_ago(2)))
    _old_run(ctx, "DEMO-1", 400)

    assert task_history.old_history(ctx, 365) == (0, 0)
    _delete_all(ctx)

    assert _saved_keys(ctx) == ["DEMO-1", "DEMO-2"]
    assert _run_keys(ctx) == ["issue DEMO-1"]


def test_a_new_run_keeps_an_old_history(ctx):
    _save(ctx, _task("DEMO-1", updated=_days_ago(400)))
    _old_run(ctx, "DEMO-1", 400)
    _old_run(ctx, "DEMO-1", 3)

    _delete_all(ctx)

    assert _saved_keys(ctx) == ["DEMO-1"]
    assert _run_keys(ctx) == ["issue DEMO-1", "issue DEMO-1"]


def test_a_run_in_progress_keeps_an_old_history(ctx):
    _save(ctx, _task("DEMO-1", updated=_days_ago(400)),
          _task("DEMO-2", "DEMO-1", updated=_days_ago(400)))
    runs_db.start_job("s", "/developer DEMO-2", main_context=ctx)

    assert task_history.old_history(ctx, 365) == (0, 0)


def test_a_subtask_keeps_the_runs_of_its_unsaved_parent(ctx):
    # Codee works on a subtask in the runs of its story.
    _save(ctx, _task("DEMO-2", "DEMO-1", updated=_days_ago(2)))
    _old_run(ctx, "DEMO-1", 400)

    _delete_all(ctx)

    assert _run_keys(ctx) == ["issue DEMO-1"]


def test_a_task_that_the_provider_does_not_have_goes_with_its_runs(ctx):
    task_history.save(ctx, "DEMO-1", [], [])
    _old_run(ctx, "DEMO-1", 400)

    _delete_all(ctx)

    assert _saved_keys(ctx) == []
    assert _run_keys(ctx) == []


def test_each_group_goes_in_one_transaction(ctx, monkeypatch):
    monkeypatch.setattr(task_history, "DELETE_BATCH", 3)
    for n in range(1, 6):
        _save(ctx, _task(f"DEMO-{n}", updated=_days_ago(400 + n)))
        _old_run(ctx, f"DEMO-{n}", 400 + n)
        _old_run(ctx, f"DEMO-{n}", 400 + n)

    assert task_history.delete_old(ctx, 365)

    # The oldest first, and only complete groups: here one in each step.
    assert _saved_keys(ctx) == ["DEMO-1", "DEMO-2", "DEMO-3", "DEMO-4"]
    assert _run_keys(ctx) == [f"issue DEMO-{n}" for n in (1, 1, 2, 2, 3, 3, 4, 4)]
    monkeypatch.setattr(task_history, "DELETE_BATCH", 4)
    assert task_history.delete_old(ctx, 365)
    assert _saved_keys(ctx) == ["DEMO-1", "DEMO-2"]
    _delete_all(ctx)
    assert _saved_keys(ctx) == []
    assert _run_keys(ctx) == []


def test_runs_of_no_task_go_in_groups(ctx, monkeypatch):
    monkeypatch.setattr(task_history, "DELETE_BATCH", 2)
    for _ in range(3):
        _old_run(ctx, "cron", 400, trigger_type="cron")

    assert task_history.delete_old(ctx, 365)
    assert len(_run_keys(ctx)) == 1
    assert task_history.delete_old(ctx, 365)
    assert not task_history.delete_old(ctx, 365)
    assert _run_keys(ctx) == []
