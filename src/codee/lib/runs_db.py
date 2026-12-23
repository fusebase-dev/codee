"""SQLite-backed log of trigger-skill runs (one row per launched Claude session).

Fail-safe by design: recording a run must never break the trigger that called it
(FR-009), and reading never raises on an empty/missing DB (FR-006).
"""
import os
import signal
import threading
from datetime import datetime, timedelta, timezone

from codee_main_context.context import CodeeMainContext

from codee_database.database import get_db_connection

_COLUMNS = ("id", "skill_name", "trigger_type", "session_id", "status", "error",
            "started_at", "ended_at", "message", "user_message", "response",
            "debug_logs")

# Codee names a session before the agent runs, but not every agent runs under
# the name it was given: Codex mints its own thread id and reports it back mid
# run. Recording the id Codee chose would leave the dashboard linking a session
# viewer to something the agent's CLI never saw, so the reported id is noted
# here on the way past and swapped in when the run is written. Kept in memory
# rather than in a column: the mapping matters only between the start of a run
# and the row that closes it, both of which happen in this process.
_agent_sessions: dict[str, str] = {}
_agent_sessions_lock = threading.Lock()

KILLED_MESSAGE = "Killed from the dashboard"
# What an agent is told when it continues a run that a Codee restart stopped.
# Its session has the rest of the conversation.
RESUME_PROMPT = ("Codee restarted while you were working, so your last step "
                 "may not have finished. Check where you stopped and continue.")


class JobKilled(RuntimeError):
    """A run someone stopped from the dashboard, as opposed to one that failed.

    Triggers treat it as handled rather than retrying it: a session stopped on
    purpose that the next tick started again would make the button pointless.
    """

    def __init__(self) -> None:
        super().__init__(KILLED_MESSAGE)


def note_agent_session(session_id: str, agent_session_id: str) -> None:
    """Remember that ``session_id``'s agent actually ran under another id."""
    if not agent_session_id or agent_session_id == session_id:
        return
    with _agent_sessions_lock:
        _agent_sessions[session_id] = agent_session_id


def agent_session(session_id: str, keep: bool = False) -> str:
    """The id the agent ran under, consuming the note unless ``keep``.

    Falls back to the given one.
    """
    with _agent_sessions_lock:
        if keep:
            return _agent_sessions.get(session_id, session_id)
        return _agent_sessions.pop(session_id, session_id)


def init(main_context: CodeeMainContext) -> None:
    """Create the runs table + index if absent, and migrate in the message column. Idempotent."""
    with get_db_connection(main_context) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_name TEXT NOT NULL,
                trigger_type TEXT NOT NULL,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                message TEXT,
                user_message TEXT,
                response TEXT,
                debug_logs TEXT
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at DESC)")
        # Migrate pre-feature DBs lacking the message column (added 003-runs-dashboard).
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        if "message" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN message TEXT")
        if "response" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN response TEXT")
        if "user_message" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN user_message TEXT")
        if "debug_logs" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN debug_logs TEXT")
        # The API price of the tokens of a run. NULL: not known.
        if "cost_usd" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN cost_usd REAL")
        if "ended_at" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN ended_at TEXT")
            conn.execute(
                "UPDATE runs SET ended_at = started_at WHERE ended_at IS NULL")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_ended_at ON runs(ended_at DESC)")
        # In-flight claude runs; a row lives only while its subprocess is running.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS active_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                message TEXT,
                started_at TEXT NOT NULL,
                agent TEXT,
                model TEXT,
                pid INTEGER,
                killed INTEGER NOT NULL DEFAULT 0,
                task_key TEXT,
                effort TEXT,
                context_tier TEXT
            )"""
        )
        # Migrate DBs created before the dashboard named the agent behind a
        # run, could stop one, or knew the task of a run.
        job_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(active_jobs)")}
        for column, kind in (("agent", "TEXT"), ("model", "TEXT"),
                             ("pid", "INTEGER"),
                             ("killed", "INTEGER NOT NULL DEFAULT 0"),
                             ("task_key", "TEXT"), ("effort", "TEXT"),
                             ("context_tier", "TEXT")):
            if column not in job_cols:
                conn.execute(
                    f"ALTER TABLE active_jobs ADD COLUMN {column} {kind}")


def record_run(skill_name, trigger_type, session_id, status, error=None, started_at=None,
               message=None, user_message=None, response=None, debug_logs=None,
               ended_at=None, cost_usd=None, *,
               main_context: CodeeMainContext) -> None:
    """Insert one run row. Never raises to the caller (FR-009)."""
    try:
        init(main_context)
        session_id = agent_session(session_id)
        if debug_logs is None:
            debug_logs = getattr(response, "debug_logs", None)
        if started_at is None:
            started_at = datetime.now(timezone.utc).isoformat()
        if ended_at is None:
            ended_at = datetime.now(timezone.utc).isoformat()
        with get_db_connection(main_context) as conn:
            conn.execute(
                "INSERT INTO runs (skill_name, trigger_type, session_id, status, error,"
                " started_at, ended_at, message, user_message, response, debug_logs,"
                " cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (skill_name, trigger_type, session_id,
                 status, error, started_at, ended_at, message, user_message, response,
                 debug_logs, cost_usd),
            )
    except Exception as exc:  # ponytail: a logging miss must never abort the skill run
        print(f"[runs_db] Failed to record run for {skill_name}: {exc}")


def recent_runs(limit: int = 100, offset: int = 0, *, search: str = "",
                main_context: CodeeMainContext) -> list[dict]:
    """Return matching runs newest-first; [] on an empty or missing DB."""
    try:
        init(main_context)
        query = search.strip()
        where = ""
        params: list = []
        if query:
            where = (
                " WHERE COALESCE(message, '') LIKE ?"
                " OR COALESCE(user_message, '') LIKE ?"
                " OR COALESCE(response, '') LIKE ?"
            )
            params.extend([f"%{query}%"] * 3)
        params.extend((limit, max(offset, 0)))
        with get_db_connection(main_context) as conn:
            rows = conn.execute(
                "SELECT id, skill_name, trigger_type, session_id, status, error,"
                " started_at, ended_at, message, user_message, response, debug_logs"
                f" FROM runs{where} ORDER BY ended_at DESC, id DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [dict(zip(_COLUMNS, row)) for row in rows]
    except Exception as exc:
        print(f"[runs_db] Failed to read recent runs: {exc}")
        return []


def counts(main_context: CodeeMainContext) -> dict:
    """Total runs and runs in the trailing 24h (UTC). Zeros on empty/missing DB; never raises."""
    try:
        init(main_context)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with get_db_connection(main_context) as conn:
            # All runs since the start, also those that the cleanup deleted.
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'runs'").fetchone()
            total = row[0] if row else 0
            last_24h = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE started_at > ?", (cutoff,)
            ).fetchone()[0]
        return {"total": total, "last_24h": last_24h}
    except Exception as exc:
        print(f"[runs_db] Failed to read counts: {exc}")
        return {"total": 0, "last_24h": 0}


def take_active_jobs(main_context: CodeeMainContext) -> list[dict]:
    """Remove the in-flight job rows a previous process left, and return them.

    Called once at executor startup. A row is left only when Codee stopped
    while its agent was running, so these are the runs to continue. Rows that
    were killed from the dashboard are dropped and not returned. [] on error.
    """
    try:
        init(main_context)
        with get_db_connection(main_context) as conn:
            rows = conn.execute(
                "DELETE FROM active_jobs RETURNING id, session_id, message,"
                " agent, model, pid, killed, task_key, effort, context_tier"
            ).fetchall()
    except Exception as exc:  # ponytail: never abort startup over bookkeeping
        print(f"[runs_db] Failed to take active jobs: {exc}")
        return []
    names = ("id", "session_id", "message", "agent", "model", "pid", "killed",
             "task_key", "effort", "context_tier")
    jobs = [dict(zip(names, row)) for row in rows]
    return [job for job in jobs if not job["killed"]]


def start_job(session_id, message, started_at=None, *, agent="", model="",
              task_key="", effort="", context_tier="",
              main_context: CodeeMainContext) -> int | None:
    """Mark a claude run as in-flight. Returns its job id (or None if logging failed).

    ``agent`` is the coding agent driving the run as a human reads it ("Codex"),
    and ``model`` the model it was told to use — both recorded so the dashboard
    can say who is working, not just what the prompt was. Either may be empty:
    a skill that names no model leaves the agent on its own default.

    ``task_key`` is set only by the run of a task. A chat can have the same
    message ("/story-qa KEY"), so the message cannot tell it.

    ``effort`` and ``context_tier`` are kept so a run that a restart stopped
    continues with the same settings.
    """
    try:
        init(main_context)
        if started_at is None:
            started_at = datetime.now(timezone.utc).isoformat()
        with get_db_connection(main_context) as conn:
            cur = conn.execute(
                "INSERT INTO active_jobs (session_id, message, started_at, agent,"
                " model, task_key, effort, context_tier)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, message, started_at, agent, model, task_key,
                 effort, context_tier),
            )
            return cur.lastrowid
    except Exception as exc:  # ponytail: a logging miss must never abort the run
        print(f"[runs_db] Failed to start job {session_id}: {exc}")
        return None


def set_job_session(job_id, session_id, *, main_context: CodeeMainContext) -> None:
    """Point an in-flight job at the session its agent actually opened.

    Only Codex needs this, and only while it is running: the dashboard builds a
    session-viewer link out of this column, and the row is gone the moment the
    run ends. No-op on None, like the rest of the job bookkeeping.
    """
    if job_id is None:
        return
    try:
        with get_db_connection(main_context) as conn:
            conn.execute("UPDATE active_jobs SET session_id = ? WHERE id = ?",
                         (session_id, job_id))
    except Exception as exc:  # ponytail: bookkeeping must never abort the run
        print(f"[runs_db] Failed to set session for job {job_id}: {exc}")


def set_job_pid(job_id, pid: int, *, main_context: CodeeMainContext) -> None:
    """Record the agent process a live job runs in, so it can be killed.

    The executor starts that process as the leader of its own process group,
    so this one id reaches everything the agent spawned too. No-op on None.
    """
    if job_id is None:
        return
    try:
        with get_db_connection(main_context) as conn:
            conn.execute("UPDATE active_jobs SET pid = ? WHERE id = ?",
                         (pid, job_id))
    except Exception as exc:  # ponytail: bookkeeping must never abort the run
        print(f"[runs_db] Failed to set pid for job {job_id}: {exc}")


def kill_job(job_id: int, *, main_context: CodeeMainContext) -> bool:
    """Stop a live job's agent and everything it started. False if it is gone.

    The row is marked first, so the executor reads the agent's exit as a kill
    rather than a failure to retry. The admin UI and the executor are separate
    processes on one host, which is why this signals by pid instead of asking.
    """
    init(main_context)
    with get_db_connection(main_context) as conn:
        row = conn.execute("SELECT pid FROM active_jobs WHERE id = ?",
                           (job_id,)).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE active_jobs SET killed = 1 WHERE id = ?",
                     (job_id,))
    pid = row[0]
    if not pid:
        # Between the row and the agent's spawn: the executor checks the mark
        # before it would read an exit, so the run still ends as killed.
        return True
    try:
        os.killpg(pid, signal.SIGTERM)
    except (AttributeError, ProcessLookupError):
        # No process groups (Windows), or the agent wasn't started as a group
        # leader: stop the agent itself.
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # already exited; its job row is about to go too
    return True


def job_killed(job_id, *, main_context: CodeeMainContext) -> bool:
    """Whether someone asked for this live job to be stopped. Never raises."""
    if job_id is None:
        return False
    try:
        with get_db_connection(main_context) as conn:
            row = conn.execute("SELECT killed FROM active_jobs WHERE id = ?",
                               (job_id,)).fetchone()
        return bool(row and row[0])
    except Exception as exc:
        print(f"[runs_db] Failed to read kill mark for job {job_id}: {exc}")
        return False


def finish_job(job_id, *, main_context: CodeeMainContext) -> None:
    """Remove an in-flight job row once its subprocess returns. No-op on None."""
    if job_id is None:
        return
    try:
        with get_db_connection(main_context) as conn:
            conn.execute("DELETE FROM active_jobs WHERE id = ?", (job_id,))
    except Exception as exc:
        print(f"[runs_db] Failed to finish job {job_id}: {exc}")


def active_jobs(main_context: CodeeMainContext) -> list[dict]:
    """In-flight jobs, youngest-first, each with elapsed seconds. [] on empty/missing DB."""
    try:
        init(main_context)
        with get_db_connection(main_context) as conn:
            rows = conn.execute(
                "SELECT id, session_id, message, started_at, agent, model, task_key"
                " FROM active_jobs"
            ).fetchall()
    except Exception as exc:
        print(f"[runs_db] Failed to read active jobs: {exc}")
        return []
    now = datetime.now(timezone.utc)
    jobs = []
    for job_id, session_id, message, started_at, agent, model, task_key in rows:
        try:
            elapsed = int(
                (now - datetime.fromisoformat(started_at)).total_seconds())
        except (ValueError, TypeError):
            elapsed = 0  # ponytail: bad timestamp -> show 0, don't drop the row
        jobs.append({"id": job_id, "session_id": session_id, "message": message,
                     "started_at": started_at, "elapsed": max(elapsed, 0),
                     "agent": agent or "", "model": model or "",
                     "history_key": task_key or ""})
    jobs.sort(key=lambda j: j["elapsed"])
    return jobs


def fmt_elapsed(secs: int) -> str:
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m}m" if h else f"{m}m {s}s" if m else f"{s}s"


def runs_by_hour(main_context: CodeeMainContext) -> list[dict]:
    """Run counts bucketed by hour over the trailing 24h (UTC), oldest-first.

    Always returns 24 buckets (so empty hours show as 0). Never raises.
    """
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    buckets = [now - timedelta(hours=h) for h in range(23, -1, -1)]
    counts = {b: 0 for b in buckets}
    try:
        init(main_context)
        with get_db_connection(main_context) as conn:
            rows = conn.execute(
                "SELECT started_at FROM runs WHERE started_at >= ?", (buckets[0].isoformat(
                ),)
            ).fetchall()
        for (ts,) in rows:
            try:
                hour = datetime.fromisoformat(ts).astimezone(timezone.utc).replace(
                    minute=0, second=0, microsecond=0)
            except (ValueError, TypeError):
                continue  # ponytail: skip a malformed timestamp, don't drop the whole chart
            if hour in counts:
                counts[hour] += 1
    except Exception as exc:
        print(f"[runs_db] Failed to bucket runs by hour: {exc}")
    return [{"hour": b.strftime("%H:00"), "runs": counts[b]} for b in buckets]
