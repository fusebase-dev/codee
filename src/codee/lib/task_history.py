"""The saved history of tasks: status changes and comments, in ``codee.db``.

The executor saves, the admin page reads. Nothing here sends a request. A save
replaces a task in one transaction, so the page sees the old or the new history
and never a part of one.

The runs of a task need no copy: ``runs`` has the finished ones and
``active_jobs`` the one in progress, both with the message ``/<skill> <key>``.
"""
import sqlite3
from bisect import bisect_left
from collections.abc import Collection, Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext
from codee_tasks_abstract.history import (ChangedTask, TaskComment, TaskHistory,
                                          TaskMove)

from codee.lib import runs_db

# The task key in the message of a run. A query uses the index only if it has
# this same expression and ``trigger_type = 'issue'``.
_RUN_TASK = "substr(message, instr(message, ' ') + 1)"

_FINISHED_RUNS = (
    "SELECT id, skill_name, session_id, status, started_at, ended_at, cost_usd"
    f" FROM runs WHERE trigger_type = 'issue' AND {_RUN_TASK} = :key")
# ``active_jobs`` has no trigger type and no skill name. Only the run of a task
# sets ``task_key``; the message of a task run is "/<skill> <key>".
_RUNS_IN_PROGRESS = (
    "SELECT NULL, substr(message, 2, instr(message, ' ') - 2), session_id,"
    " 'running', started_at, NULL, NULL"
    " FROM active_jobs WHERE task_key = :key")

_TASK_COLUMNS = "key, parent_key, parent_title, title, type, status, updated"


@dataclass(frozen=True)
class TaskRun:
    """A run with only the start of its answer: a task can have thousands."""

    # ``None`` while the agent works: the run has no row in ``runs`` yet.
    id: int | None
    skill_name: str
    session_id: str
    status: str
    started_at: str
    ended_at: str | None
    # Markdown, cut after some hundred characters. Only a run that was active
    # at a move of the task has it: only such an answer can be a reason.
    answer: str = ""
    # The API price of its tokens. ``None``: not known, or the run works.
    cost_usd: float | None = None


@dataclass(frozen=True)
class SavedPath:
    """All that the path of one task needs, before a person opens a step."""

    # With an empty ``body`` in each comment. An empty ``updated`` means that
    # the provider does not have the task and there was no copy to keep.
    task: TaskHistory
    runs: list[TaskRun]
    # Codee works on a subtask in the runs of its parent.
    parent_runs: list[TaskRun]
    # Empty if the parent is not saved.
    parent_type: str
    # With their moves, without their comments.
    subtasks: list[TaskHistory]


@dataclass(frozen=True)
class StepDetails:
    """The long texts of one step: full comments, and complete rows of ``runs``."""

    comments: list[TaskComment]
    runs: list[dict]


def init(context: CodeeMainContext) -> None:
    """Create the tables and the index on ``runs`` if absent. Idempotent."""
    runs_db.init(context)
    with closing(get_db_connection(context)) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS task_history (
                key TEXT PRIMARY KEY,
                parent_key TEXT NOT NULL,
                parent_title TEXT NOT NULL,
                title TEXT NOT NULL,
                type TEXT NOT NULL,
                status TEXT NOT NULL,
                updated TEXT NOT NULL
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_task_history_parent"
                     " ON task_history(parent_key)")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS task_moves (
                task_key TEXT NOT NULL,
                position INTEGER NOT NULL,
                at TEXT NOT NULL,
                to_status TEXT NOT NULL,
                author TEXT NOT NULL,
                is_codee INTEGER,
                PRIMARY KEY (task_key, position)
            ) WITHOUT ROWID""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS task_comments (
                task_key TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                at TEXT NOT NULL,
                author TEXT NOT NULL,
                is_codee INTEGER,
                summary TEXT NOT NULL,
                body TEXT NOT NULL,
                PRIMARY KEY (task_key, comment_id)
            )""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS task_history_check (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                checked_at TEXT NOT NULL
            )""")
        # The queries of the path and of the deletion read only these two
        # indexes, never a row of ``runs``: in a row, ``ended_at`` comes after
        # the long answer, and a cold read of thousands of rows takes seconds.
        # The index before the cost of a run: a query that needs the cost
        # cannot use it.
        conn.execute("DROP INDEX IF EXISTS idx_runs_task_path")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_task_path_cost"
            f" ON runs({_RUN_TASK}, started_at, ended_at, skill_name,"
            " session_id, status, message, cost_usd)"
            " WHERE trigger_type = 'issue'")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_not_task"
            " ON runs(started_at) WHERE trigger_type <> 'issue'")


def saved_versions(context: CodeeMainContext, key: str) -> dict[str, str]:
    """``updated`` of the saved task and of each of its saved subtasks, by key."""
    init(context)
    with closing(get_db_connection(context)) as conn:
        return dict(conn.execute(
            "SELECT key, updated FROM task_history"
            " WHERE key = ? OR parent_key = ?", (key, key)))


def save(context: CodeeMainContext, key: str, keys: Collection[str],
         changed: Iterable[TaskHistory]) -> None:
    """Save one task with its subtasks, in one transaction.

    ``keys`` names the task and all its subtasks as the provider has them now.
    ``changed`` has the full history of those that differ from the saved copy.

    If ``key`` is not in ``keys``, the provider does not have the task. Then a
    saved copy stays. With no copy, an empty row says not to ask again.
    """
    init(context)
    with closing(get_db_connection(context)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if key not in keys:
            conn.execute(
                f"INSERT OR IGNORE INTO task_history ({_TASK_COLUMNS})"
                " VALUES (?, '', '', '', '', '', '')", (key,))
            return
        saved_subtasks = conn.execute(
            "SELECT key FROM task_history WHERE parent_key = ?",
            (key,)).fetchall()
        for (subtask_key,) in saved_subtasks:
            if subtask_key not in keys:
                _delete(conn, subtask_key)
        for task in changed:
            _delete(conn, task.key)
            _insert(conn, task)


def _delete(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM task_history WHERE key = ?", (key,))
    conn.execute("DELETE FROM task_moves WHERE task_key = ?", (key,))
    conn.execute("DELETE FROM task_comments WHERE task_key = ?", (key,))


def _insert(conn: sqlite3.Connection, task: TaskHistory) -> None:
    conn.execute(
        f"INSERT INTO task_history ({_TASK_COLUMNS})"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (task.key, task.parent_key, task.parent_title, task.title, task.type,
         task.status, task.updated))
    conn.executemany(
        "INSERT INTO task_moves (task_key, position, at, to_status, author,"
        " is_codee) VALUES (?, ?, ?, ?, ?, ?)",
        [(task.key, position, move.at, move.to_status, move.author,
          move.is_codee) for position, move in enumerate(task.moves)])
    conn.executemany(
        "INSERT INTO task_comments (task_key, comment_id, at, author, is_codee,"
        " summary, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(task.key, comment.id, comment.at, comment.author, comment.is_codee,
          comment.summary, comment.body) for comment in task.comments])


def tasks_to_save(context: CodeeMainContext,
                  changed: Iterable[ChangedTask]) -> list[str]:
    """Which tasks to save again after these changes in the provider.

    A subtask is saved with its parent. A task that is not saved, and whose
    parent is not saved, is ignored: Codee never worked on it.
    """
    init(context)
    with closing(get_db_connection(context)) as conn:
        saved = dict(conn.execute("SELECT key, updated FROM task_history"))
    result: list[str] = []
    for task in changed:
        if saved.get(task.key) == task.updated:
            continue
        key = task.parent_key if task.parent_key in saved else task.key
        if key in saved and key not in result:
            result.append(key)
    return result


def unsaved_tasks(context: CodeeMainContext) -> list[str]:
    """Tasks that have finished runs but no saved history, newest run first."""
    init(context)
    with closing(get_db_connection(context)) as conn:
        # A message of another form gives a text with spaces, not a key.
        rows = conn.execute(
            f"SELECT {_RUN_TASK} AS task_key FROM runs"
            " WHERE trigger_type = 'issue' GROUP BY task_key"
            " HAVING task_key <> '' AND instr(task_key, ' ') = 0"
            " AND task_key NOT IN (SELECT key FROM task_history)"
            " ORDER BY MAX(started_at) DESC").fetchall()
    return [task_key for (task_key,) in rows]


def last_check(context: CodeeMainContext) -> str | None:
    """When the last complete check for changed tasks was, ``None`` before it."""
    init(context)
    with closing(get_db_connection(context)) as conn:
        row = conn.execute(
            "SELECT checked_at FROM task_history_check").fetchone()
    return row[0] if row else None


def set_last_check(context: CodeeMainContext, checked_at: str) -> None:
    init(context)
    with closing(get_db_connection(context)) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO task_history_check"
                     " (id, checked_at) VALUES (1, ?)", (checked_at,))


def task_runs(context: CodeeMainContext, key: str) -> list[TaskRun]:
    """The finished runs of a task and the one in progress, oldest first."""
    init(context)
    with closing(get_db_connection(context)) as conn:
        return _runs(conn, key)


def read_path(context: CodeeMainContext, key: str) -> SavedPath | None:
    """The path data of one task, ``None`` if its history is not saved."""
    init(context)
    with closing(get_db_connection(context)) as conn:
        # One read transaction: a save cannot come between these queries.
        conn.execute("BEGIN")
        row = conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM task_history WHERE key = ?",
            (key,)).fetchone()
        if row is None:
            return None
        comments = conn.execute(
            "SELECT comment_id, at, author, is_codee, summary, ''"
            " FROM task_comments WHERE task_key = ? ORDER BY at, rowid",
            (key,)).fetchall()
        task = TaskHistory(*row, moves=_moves(conn, key),
                           comments=[_comment(*c) for c in comments])
        parent = conn.execute("SELECT type FROM task_history WHERE key = ?",
                              (task.parent_key,)).fetchone()
        # A shorter key first, so that DEMO-9 comes before DEMO-10.
        subtasks = conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM task_history WHERE parent_key = ?"
            " ORDER BY length(key), key", (key,)).fetchall()
        runs = _runs(conn, key)
        parent_runs = _runs(conn, task.parent_key) if task.parent_key else []
        moved = sorted(datetime.fromisoformat(move.at) for move in task.moves)
        return SavedPath(
            task=task,
            runs=_with_answers(conn, runs, moved),
            parent_runs=_with_answers(conn, parent_runs, moved),
            parent_type=parent[0] if parent else "",
            subtasks=[TaskHistory(*s, moves=_moves(conn, s[0]))
                      for s in subtasks])


def read_step(context: CodeeMainContext, key: str, comment_ids: Collection[str],
              run_ids: Collection[int]) -> StepDetails:
    """The full comments and runs of one step, oldest first.

    The path decides what belongs to a step, so the caller gives the ids.
    """
    init(context)
    with closing(get_db_connection(context)) as conn:
        comments = conn.execute(
            "SELECT comment_id, at, author, is_codee, summary, body"
            " FROM task_comments WHERE task_key = ?"
            f" AND comment_id IN ({_marks(comment_ids)}) ORDER BY at, rowid",
            (key, *comment_ids)).fetchall()
        conn.row_factory = sqlite3.Row
        runs = conn.execute(
            f"SELECT * FROM runs WHERE id IN ({_marks(run_ids)})"
            " ORDER BY started_at, id", (*run_ids,)).fetchall()
    return StepDetails(comments=[_comment(*c) for c in comments],
                       runs=[dict(run) for run in runs])


# About so many rows in one transaction of the deletion.
DELETE_BATCH = 1000


def old_history(context: CodeeMainContext, days: int) -> tuple[int, int]:
    """How many runs and saved tasks ``delete_old`` deletes for this period."""
    init(context)
    with closing(get_db_connection(context)) as conn:
        groups, cutoff = _old_groups(conn, days)
        other_runs = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE trigger_type <> 'issue'"
            " AND started_at < ?", (cutoff,)).fetchone()[0]
    return (sum(group.runs for group in groups) + other_runs,
            sum(len(group.tasks) for group in groups))


def delete_old(context: CodeeMainContext, days: int) -> bool:
    """Delete one group of old rows. False when nothing older is left.

    The history of a story goes with its subtasks and with all their runs, in
    one transaction. So a path is complete or gone, and a task with no saved
    history has no runs that could save it again. A run that belongs to no
    task goes when it is older than the period.
    """
    init(context)
    with closing(get_db_connection(context)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        groups, cutoff = _old_groups(conn, days)
        tasks: list[str] = []
        run_keys: list[str] = []
        rows = 0
        for group in groups:
            if rows >= DELETE_BATCH:
                break
            tasks += group.tasks
            run_keys += group.run_keys
            rows += group.runs + len(group.tasks)
        for key in tasks:
            _delete(conn, key)
        conn.execute(
            "DELETE FROM runs WHERE trigger_type = 'issue'"
            f" AND {_RUN_TASK} IN ({_marks(run_keys)})", run_keys)
        if groups:
            return True
        return conn.execute(
            "DELETE FROM runs WHERE id IN (SELECT id FROM runs"
            " WHERE trigger_type <> 'issue' AND started_at < ? LIMIT ?)",
            (cutoff, DELETE_BATCH)).rowcount > 0


@dataclass
class _Group:
    """A saved task with its saved subtasks, or the key of runs with no history."""

    tasks: list[str]
    run_keys: list[str]
    runs: int


def _old_groups(conn: sqlite3.Connection,
                days: int) -> tuple[list[_Group], str]:
    """Groups with no change and no run in the period, oldest first."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    saved = {key: (parent_key, updated) for key, parent_key, updated
             in conn.execute("SELECT key, parent_key, updated FROM task_history")}
    runs = {key: (count, last) for key, count, last in conn.execute(
        f"SELECT {_RUN_TASK}, COUNT(*), MAX(started_at) FROM runs"
        " WHERE trigger_type = 'issue' GROUP BY 1")}

    def group_of(key: str) -> str:
        parent_key = saved[key][0] if key in saved else ""
        return parent_key if parent_key in saved else key

    groups: dict[str, _Group] = {}
    newest: dict[str, str] = {}
    for key in saved.keys() | runs.keys():
        root = group_of(key)
        group = groups.setdefault(root, _Group([], [], 0))
        count, last = runs.get(key, (0, ""))
        if key in saved:
            group.tasks.append(key)
        if count:
            group.run_keys.append(key)
            group.runs += count
        newest[root] = max(newest.get(root, ""), saved.get(key, ("", ""))[1],
                           last)
    stay = {root for root, time in newest.items() if time >= cutoff}
    stay |= {group_of(key) for (key,) in conn.execute(
        f"SELECT {_RUN_TASK} FROM active_jobs WHERE message LIKE '/% %'")}
    # A subtask with no saved parent shows the runs of the parent too.
    stay |= {parent_key for key, (parent_key, _) in saved.items()
             if group_of(key) in stay}
    old = sorted((newest[root], root) for root in groups if root not in stay)
    return [groups[root] for _, root in old], cutoff


def _marks(values: Collection) -> str:
    return ", ".join("?" * len(values))


def _runs(conn: sqlite3.Connection, key: str) -> list[TaskRun]:
    rows = conn.execute(
        f"{_FINISHED_RUNS} UNION ALL {_RUNS_IN_PROGRESS} ORDER BY started_at",
        {"key": key})
    return [TaskRun(*row[:6], cost_usd=row[6]) for row in rows]


def _with_answers(conn: sqlite3.Connection, runs: list[TaskRun],
                  moved: list[datetime]) -> list[TaskRun]:
    """Add the answer to each finished run that was active at a move."""
    ids = []
    for run in runs:
        if run.ended_at is None:
            continue
        place = bisect_left(moved, datetime.fromisoformat(run.started_at))
        if (place < len(moved)
                and moved[place] <= datetime.fromisoformat(run.ended_at)):
            ids.append(run.id)
    answers = dict(conn.execute(
        "SELECT id, substr(coalesce(response, ''), 1, 600) FROM runs"
        f" WHERE id IN ({_marks(ids)})", ids))
    return [replace(run, answer=answers[run.id]) if run.id in answers else run
            for run in runs]


def _moves(conn: sqlite3.Connection, key: str) -> list[TaskMove]:
    rows = conn.execute(
        "SELECT at, to_status, author, is_codee FROM task_moves"
        " WHERE task_key = ? ORDER BY position", (key,))
    return [TaskMove(at, to_status, author, _flag(is_codee))
            for at, to_status, author, is_codee in rows]


def _comment(comment_id: str, at: str, author: str, is_codee: int | None,
             summary: str, body: str) -> TaskComment:
    return TaskComment(comment_id, at, author, _flag(is_codee), summary, body)


def _flag(value: int | None) -> bool | None:
    """SQLite has no boolean. ``None`` stays: the provider does not know it."""
    return None if value is None else bool(value)
