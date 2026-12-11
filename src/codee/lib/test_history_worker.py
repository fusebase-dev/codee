import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from codee_main_context.context import CodeeMainContext
from codee_tasks_abstract.history import ChangedTask, TaskHistory
from codee_tasks_abstract.provider import TasksProviderError

from codee.lib import history_worker, runs_db, task_history
from codee.lib.history_worker import MAX_TRIES, HistoryWorker

DOWN = TasksProviderError("no answer")
BAD_DATA = KeyError("body")


class FakeProvider:
    """Tasks in memory: key -> (parent key, updated)."""

    def __init__(self) -> None:
        self.tasks: dict[str, tuple[str, str]] = {}
        # What a check gives. Like Jira, it gives a change more than once.
        self.changed: list[str] = []
        self.errors: dict[str, Exception] = {}
        self.calls: list[str] = []
        self.since: list[str] = []
        self.configured = True
        self.on_read = lambda key: None

    def is_configured(self) -> bool:
        return self.configured

    def changed_tasks(self, since):
        self.calls.append("check")
        self.since.append(since)
        if "check" in self.errors:
            raise self.errors["check"]
        return [ChangedTask(key, *self.tasks[key]) for key in self.changed]

    def read_history(self, key, saved):
        self.calls.append(key)
        self.on_read(key)
        if key in self.errors:
            raise self.errors[key]
        keys = [k for k, (parent, _) in self.tasks.items() if key in (k, parent)]
        if key not in keys:
            return [], []
        return keys, [
            TaskHistory(k, self.tasks[k][0], "", k, "Task", "Ready",
                        self.tasks[k][1])
            for k in keys if saved.get(k) != self.tasks[k][1]]


@pytest.fixture
def ctx(tmp_path):
    return CodeeMainContext(data_dir=tmp_path)


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def worker(ctx, provider):
    return HistoryWorker(ctx, lambda: provider)


def _at(minute: int) -> str:
    return f"2026-12-10T09:{minute:02}:00+00:00"


def _run(ctx, key: str, minute: int) -> None:
    runs_db.record_run("developer", "issue", "s", "succeeded",
                       started_at=_at(minute), message=f"/developer {key}",
                       main_context=ctx)


def _minute_passes(worker) -> None:
    worker._next_check = 0.0


def _work(worker) -> None:
    """Work until nothing is left, or until an error ends the round."""
    while worker.tick():
        pass


def _saved(ctx, key: str) -> str | None:
    return task_history.saved_versions(ctx, key).get(key)


def test_order_is_runs_then_check_then_older_tasks_newest_first(
        ctx, provider, worker):
    provider.tasks = {f"DEMO-{n}": ("", _at(n)) for n in (1, 2, 3)}
    _run(ctx, "DEMO-1", 1)
    _run(ctx, "DEMO-2", 2)
    worker.add("DEMO-3")

    _work(worker)

    assert provider.calls == ["DEMO-3", "check", "DEMO-2", "DEMO-1"]


def test_a_task_from_a_run_goes_before_the_other_older_tasks(
        ctx, provider, worker):
    provider.tasks = {f"DEMO-{n}": ("", _at(n)) for n in (1, 2, 3)}
    _run(ctx, "DEMO-1", 1)
    _run(ctx, "DEMO-2", 2)
    provider.on_read = lambda key: key == "DEMO-2" and worker.add("DEMO-3")

    _work(worker)

    assert provider.calls == ["check", "DEMO-2", "DEMO-3", "DEMO-1"]


def test_a_task_from_a_run_goes_before_the_other_changed_tasks(
        ctx, provider, worker):
    provider.tasks = {f"DEMO-{n}": ("", _at(1)) for n in (1, 2, 3)}
    worker.add("DEMO-1")
    worker.add("DEMO-2")
    _work(worker)
    provider.tasks |= {"DEMO-1": ("", _at(2)), "DEMO-2": ("", _at(2))}
    provider.changed = ["DEMO-1", "DEMO-2"]
    provider.calls.clear()
    provider.on_read = lambda key: key == "DEMO-1" and worker.add("DEMO-3")

    _minute_passes(worker)
    _work(worker)

    assert provider.calls == ["check", "DEMO-1", "DEMO-3", "DEMO-2"]


def test_an_agent_that_stops_during_the_save_gets_one_more_save(
        provider, worker):
    provider.tasks = {"DEMO-1": ("", _at(1))}

    def agent_stops(key):
        provider.on_read = lambda key: None
        worker.add(key)

    provider.on_read = agent_stops
    worker.add("DEMO-1")
    _work(worker)

    assert provider.calls == ["DEMO-1", "DEMO-1", "check"]


def test_changes_of_people_are_saved_and_unknown_tasks_are_ignored(
        ctx, provider, worker):
    provider.tasks = {"DEMO-1": ("", _at(1))}
    worker.add("DEMO-1")
    _work(worker)
    # A move of the story, a new subtask, and a task that Codee never had.
    provider.tasks = {"DEMO-1": ("", _at(5)), "DEMO-2": ("DEMO-1", _at(5)),
                      "DEMO-9": ("", _at(5))}
    provider.changed = ["DEMO-1", "DEMO-2", "DEMO-9"]

    _minute_passes(worker)
    _work(worker)

    assert task_history.saved_versions(ctx, "DEMO-1") == {
        "DEMO-1": _at(5), "DEMO-2": _at(5)}
    assert _saved(ctx, "DEMO-9") is None


def test_the_check_runs_once_a_minute(provider, worker):
    _work(worker)
    _work(worker)
    assert provider.calls == ["check"]

    _minute_passes(worker)
    _work(worker)
    assert provider.calls == ["check", "check"]


def test_each_check_starts_at_the_start_of_the_last_one(
        ctx, provider, worker, monkeypatch):
    task_history.set_last_check(ctx, _at(0))
    times = iter([_at(1), _at(2)])
    monkeypatch.setattr(history_worker, "_now", lambda: next(times))

    _work(worker)
    _minute_passes(worker)
    _work(worker)

    assert provider.since == [_at(0), _at(1)]
    assert task_history.last_check(ctx) == _at(2)


def test_the_first_check_starts_before_the_first_save(ctx, provider, worker):
    """The provider stops after the first save, and a person moves the task."""
    provider.tasks = {"DEMO-1": ("", _at(1))}
    at_the_save = []
    provider.on_read = lambda key: at_the_save.append(
        task_history.last_check(ctx))
    provider.errors["check"] = DOWN
    worker.add("DEMO-1")
    with pytest.raises(TasksProviderError):
        _work(worker)

    assert provider.since == at_the_save
    assert at_the_save[0] is not None


def test_the_last_check_stays_when_the_provider_gives_no_answer(
        ctx, provider, worker):
    task_history.set_last_check(ctx, _at(0))
    provider.errors["check"] = DOWN

    with pytest.raises(TasksProviderError):
        worker.tick()

    assert task_history.last_check(ctx) == _at(0)


def test_the_last_check_stays_when_a_save_is_not_complete(
        ctx, provider, worker):
    provider.tasks = {"DEMO-1": ("", _at(1)), "DEMO-2": ("", _at(1))}
    worker.add("DEMO-1")
    worker.add("DEMO-2")
    _work(worker)
    task_history.set_last_check(ctx, _at(1))
    provider.tasks = {"DEMO-1": ("", _at(5)), "DEMO-2": ("", _at(5))}
    provider.changed = ["DEMO-1", "DEMO-2"]
    provider.errors["DEMO-2"] = DOWN

    _minute_passes(worker)
    with pytest.raises(TasksProviderError):
        worker.tick()
    assert task_history.last_check(ctx) == _at(1)

    provider.errors.clear()
    _work(worker)
    assert provider.since[-1] == _at(1)
    assert _saved(ctx, "DEMO-2") == _at(5)
    assert task_history.last_check(ctx) > _at(1)


def test_a_task_from_a_run_waits_until_the_provider_answers(
        ctx, provider, worker):
    provider.tasks = {"DEMO-1": ("", _at(1)), "DEMO-2": ("", _at(1))}
    _run(ctx, "DEMO-2", 1)
    provider.errors = {"DEMO-1": DOWN, "check": DOWN}
    worker.add("DEMO-1")

    # Longer than MAX_TRIES: an outage uses no tries.
    for _ in range(MAX_TRIES + 5):
        with pytest.raises(TasksProviderError):
            worker.tick()
    provider.errors.clear()
    provider.calls.clear()
    _work(worker)

    assert provider.calls == ["check", "DEMO-1", "DEMO-2"]
    assert _saved(ctx, "DEMO-1") == _at(1)


def test_one_task_that_the_provider_never_gives_does_not_stop_the_others(
        ctx, provider, worker, caplog):
    provider.tasks = {f"DEMO-{n}": ("", _at(1)) for n in (1, 2, 3)}
    worker.add("DEMO-1")
    worker.add("DEMO-2")
    _work(worker)
    provider.tasks |= {"DEMO-1": ("", _at(5)), "DEMO-2": ("", _at(5))}
    provider.changed = ["DEMO-1", "DEMO-2"]
    provider.errors["DEMO-1"] = DOWN
    _run(ctx, "DEMO-3", 1)
    _minute_passes(worker)

    for _ in range(MAX_TRIES - 1):
        with pytest.raises(TasksProviderError):
            _work(worker)
    # The others of the same check are saved in the second try at the latest.
    assert _saved(ctx, "DEMO-2") == _at(5)
    _work(worker)

    assert _saved(ctx, "DEMO-3") == _at(1)
    assert caplog.text.count("history of DEMO-1 cannot be saved") == 1


def test_bad_data_of_one_task_does_not_stop_the_check(
        ctx, provider, worker, caplog):
    provider.tasks = {"DEMO-1": ("", _at(1)), "DEMO-2": ("", _at(1))}
    worker.add("DEMO-1")
    worker.add("DEMO-2")
    _work(worker)
    task_history.set_last_check(ctx, _at(1))
    provider.tasks = {"DEMO-1": ("", _at(5)), "DEMO-2": ("", _at(5))}
    provider.changed = ["DEMO-1", "DEMO-2"]
    provider.errors["DEMO-1"] = BAD_DATA
    provider.calls.clear()

    for _ in range(3):
        _minute_passes(worker)
        _work(worker)

    # The same change comes 3 times, but the task is tried once.
    assert provider.calls == ["check", "DEMO-1", "DEMO-2", "check", "check"]
    assert _saved(ctx, "DEMO-2") == _at(5)
    assert task_history.last_check(ctx) > _at(1)
    assert caplog.text.count("history of DEMO-1 cannot be saved: KeyError") == 1


@pytest.mark.parametrize("changed_key", ["DEMO-1", "DEMO-2"])
def test_a_new_change_tries_a_failed_task_again(
        ctx, provider, worker, changed_key):
    """Also when the task has no saved copy, and when its subtask changed."""
    provider.tasks = {"DEMO-1": ("", _at(1)), "DEMO-2": ("DEMO-1", _at(1))}
    _run(ctx, "DEMO-1", 1)
    provider.errors["DEMO-1"] = BAD_DATA
    _work(worker)
    _minute_passes(worker)
    _work(worker)
    assert provider.calls == ["check", "DEMO-1", "check"]

    provider.errors.clear()
    parent, _ = provider.tasks[changed_key]
    provider.tasks[changed_key] = (parent, _at(5))
    provider.changed = [changed_key]
    _minute_passes(worker)
    _work(worker)

    assert _saved(ctx, changed_key) == _at(5)


def test_a_run_tries_a_failed_task_again(ctx, provider, worker):
    provider.tasks = {"DEMO-1": ("", _at(1))}
    provider.errors["DEMO-1"] = BAD_DATA
    worker.add("DEMO-1")
    _work(worker)
    provider.errors.clear()

    worker.add("DEMO-1")
    _work(worker)

    assert _saved(ctx, "DEMO-1") == _at(1)


def test_a_locked_database_is_not_an_error_of_the_task(
        ctx, provider, worker, monkeypatch):
    provider.tasks = {"DEMO-1": ("", _at(1))}
    worker.add("DEMO-1")
    with monkeypatch.context() as patch:
        def locked(*args):
            raise sqlite3.OperationalError("database is locked")
        patch.setattr(task_history, "save", locked)
        with pytest.raises(sqlite3.OperationalError):
            worker.tick()

    _work(worker)

    assert _saved(ctx, "DEMO-1") == _at(1)


def test_a_task_that_the_provider_does_not_have_is_asked_once(
        ctx, provider, worker):
    _run(ctx, "DEMO-1", 1)

    _work(worker)
    _work(worker)

    assert provider.calls == ["check", "DEMO-1"]


def test_no_requests_without_a_provider_in_settings(ctx, provider, worker):
    provider.configured = False
    _run(ctx, "DEMO-1", 1)
    worker.add("DEMO-1")

    assert worker.tick() is False
    assert provider.calls == []
    assert task_history.last_check(ctx) is None


def test_the_worker_uses_the_current_provider(ctx):
    providers = [FakeProvider(), FakeProvider()]
    current = providers[0]
    worker = HistoryWorker(ctx, lambda: current)
    _work(worker)

    current = providers[1]
    _minute_passes(worker)
    _work(worker)

    assert [p.calls for p in providers] == [["check"], ["check"]]


def test_the_thread_saves_at_once_and_goes_on_after_an_error(
        ctx, provider, worker, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    errors = [DOWN, ValueError("not known")]
    tick = worker.tick
    done = threading.Event()

    def tick_after_two_errors():
        if errors:
            raise errors.pop(0)
        worked = tick()
        if not worked and _saved(ctx, "DEMO-1"):
            done.set()
        return worked

    monkeypatch.setattr(worker, "tick", tick_after_two_errors)
    monkeypatch.setattr(history_worker.time, "sleep", lambda seconds: None)
    provider.tasks = {"DEMO-1": ("", _at(1))}
    worker.start()
    started = time.monotonic()
    worker.add("DEMO-1")

    assert done.wait(10)
    assert time.monotonic() - started < 10
    assert "next try in 60s: no answer" in caplog.text
    assert "Task history failed: not known" in caplog.text


def _old_run(ctx, key: str, days: int = 400) -> None:
    started = datetime.now(timezone.utc) - timedelta(days=days)
    runs_db.record_run("developer", "issue", "s", "succeeded",
                       started_at=started.isoformat(),
                       message=f"/developer {key}", main_context=ctx)


def test_old_runs_go_before_the_search_for_older_tasks(ctx, provider, worker):
    provider.tasks = {"DEMO-1": ("", _at(1)), "DEMO-2": ("", _at(2))}
    _old_run(ctx, "DEMO-1")
    _old_run(ctx, "DEMO-2", days=3)

    _work(worker)

    # DEMO-1 is older than the period, so Codee does not ask for it.
    assert provider.calls == ["check", "DEMO-2"]
    assert task_history.unsaved_tasks(ctx) == []


def test_the_deletion_is_once_a_day_or_after_a_new_period(
        ctx, provider, worker, monkeypatch):
    calls = []
    monkeypatch.setattr(task_history, "delete_old",
                        lambda context, days: calls.append(days) and False)
    _work(worker)
    _work(worker)
    assert calls == [365]

    # A new period works with no restart.
    ctx.settings.history_days = 30
    _work(worker)
    assert calls == [365, 30]

    worker._next_cleanup = 0.0
    _work(worker)
    assert calls == [365, 30, 30]
