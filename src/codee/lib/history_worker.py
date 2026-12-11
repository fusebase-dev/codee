"""Saves the history of tasks in the background, for the page Task history.

The page reads only ``codee.db``, so this thread keeps the copy current. It
saves one task at a time and sends one request at a time. The order:

1. tasks from runs: an agent took the task, or it stopped
2. each minute, the tasks that changed in the provider since the last check
3. tasks from runs that the provider could not give before
4. at the start, once a day and after a new period: delete old history and runs
5. older tasks that have runs but no saved history, one by one
"""
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from codee_main_context.context import CodeeMainContext
from codee_main_context.logging import get_logger
from codee_tasks_abstract.history import ChangedTask
from codee_tasks_abstract.provider import (AbstractTasksProvider,
                                           TasksProviderError)

from codee.lib import task_history

log = get_logger(__name__)

CHECK_SECONDS = 60
CLEANUP_SECONDS = 24 * 60 * 60
# Between two groups of the deletion, so that agents and the page can write.
CLEANUP_PAUSE = 0.2
# After so many provider errors for one task, the error belongs to the task.
# Without a limit, one task that the provider never gives stops all others.
MAX_TRIES = 10

# No answer from the provider, or a database that is locked: wait, try again.
_TRY_AGAIN = (TasksProviderError, sqlite3.OperationalError)


class HistoryWorker:
    """One daemon thread of the executor. It also works while Codee is paused."""

    def __init__(self, context: CodeeMainContext,
                 provider: Callable[[], AbstractTasksProvider]) -> None:
        self.context = context
        # A function, because new settings replace the provider.
        self.provider = provider
        self._lock = threading.Lock()
        self._wake = threading.Event()
        # Tasks from runs. A dict, because it keeps the order.
        self._from_runs: dict[str, None] = {}
        self._next_check = 0.0
        # How many times the provider gave an error for a task.
        self._tries: dict[str, int] = {}
        # Tasks that cannot be saved. Only a new change or a run tries again.
        self._failed: set[str] = set()
        # The changes of failed tasks that the last check already tried. The
        # provider gives a change more than once, because checks overlap.
        self._tried_changes: set[ChangedTask] = set()
        # The period of the last complete deletion, and when the next one is.
        self._cleanup_days = 0
        self._next_cleanup = 0.0

    def start(self) -> None:
        threading.Thread(target=self._run_forever, name="task-history",
                         daemon=True).start()

    def add(self, key: str) -> None:
        """Save this task soon. Returns at once."""
        with self._lock:
            self._from_runs[key] = None
        self._wake.set()

    def _run_forever(self) -> None:
        while True:
            self._wake.clear()
            try:
                worked = self.tick()
            except _TRY_AGAIN as exc:
                log.warning("Task history is not current, next try in %ss: %s",
                            CHECK_SECONDS, exc)
                time.sleep(CHECK_SECONDS)
            except Exception as exc:
                log.exception("Task history failed: %s", exc)
                time.sleep(CHECK_SECONDS)
            else:
                if not worked:
                    until_check = self._next_check - time.monotonic()
                    self._wake.wait(max(1.0, until_check))

    def tick(self) -> bool:
        """Do the next piece of work. False if there is nothing to do now."""
        provider = self.provider()
        if not provider.is_configured():
            return False
        if task_history.last_check(self.context) is None:
            # Before the first save, so that no later change is missed.
            task_history.set_last_check(self.context, _now())
        if self._save_from_runs(provider, again=False):
            return True
        if time.monotonic() >= self._next_check:
            self._check(provider)
            return True
        if self._save_from_runs(provider, again=True):
            return True
        if self._cleanup():
            return True
        for key in task_history.unsaved_tasks(self.context):
            if key not in self._failed:
                self._save(provider, key)
                return True
        return False

    def _cleanup(self) -> bool:
        """Delete one group of old rows. False when nothing is to delete now."""
        days = self.context.settings.history_days
        if (days == self._cleanup_days
                and time.monotonic() < self._next_cleanup):
            return False
        if task_history.delete_old(self.context, days):
            time.sleep(CLEANUP_PAUSE)
            return True
        self._cleanup_days = days
        self._next_cleanup = time.monotonic() + CLEANUP_SECONDS
        return False

    def _save_from_runs(self, provider: AbstractTasksProvider,
                        again: bool) -> bool:
        """Save one task from a run: a new one, or one to try again."""
        with self._lock:
            keys = [key for key in self._from_runs
                    if (key in self._tries) == again]
            if not keys:
                return False
            key = min(keys, key=self._tries_of)
            # Removed before the save: the agent can stop during the save, and
            # then the task must be saved once more.
            del self._from_runs[key]
        try:
            self._save(provider, key)
        except _TRY_AGAIN:
            self.add(key)
            raise
        return True

    def _check(self, provider: AbstractTasksProvider) -> None:
        """Save all tasks that changed since the last check.

        The time of the check is saved last. After an error or a restart, the
        next check starts at the old time and finds the same changes again.
        """
        checked_at = _now()
        next_check = time.monotonic() + CHECK_SECONDS
        changed = provider.changed_tasks(task_history.last_check(self.context))
        new = [task for task in changed if task not in self._tried_changes]
        keys = task_history.tasks_to_save(self.context, new)
        # A failed task can have no saved copy, so the list above misses it.
        keys += [key for task in new for key in (task.parent_key, task.key)
                 if key in self._failed]
        for key in sorted(dict.fromkeys(keys), key=self._tries_of):
            while self._save_from_runs(provider, again=False):
                pass
            self._save(provider, key)
        self._tried_changes = {
            task for task in changed
            if task.key in self._failed or task.parent_key in self._failed}
        task_history.set_last_check(self.context, checked_at)
        self._next_check = next_check

    def _save(self, provider: AbstractTasksProvider, key: str) -> None:
        """Save a task with its subtasks. Raises only if it must wait."""
        try:
            saved = task_history.saved_versions(self.context, key)
            keys, changed = provider.read_history(key, saved)
            task_history.save(self.context, key, keys, changed)
        except Exception as exc:
            if isinstance(exc, _TRY_AGAIN):
                self._tries[key] = self._tries_of(key) + 1
                if self._tries[key] < MAX_TRIES:
                    # The check comes first in the next round. If the provider
                    # is down, the check fails and this task loses no try.
                    self._next_check = 0.0
                    raise
            log.error("The history of %s cannot be saved: %s: %s",
                      key, type(exc).__name__, exc)
            log.debug("Saving %s failed", key, exc_info=True)
            self._failed.add(key)
        else:
            self._failed.discard(key)
        self._tries.pop(key, None)

    def _tries_of(self, key: str) -> int:
        return self._tries.get(key, 0)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
