import signal
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from codee_main_context.context import CodeeMainContext

from codee_database.database import get_db_connection

from codee.lib import runs_db


def _ctx(data_dir: Path) -> CodeeMainContext:
    return CodeeMainContext(data_dir=data_dir)


def _bad_ctx(tmp_path: Path) -> CodeeMainContext:
    # A data_dir that doesn't exist -> sqlite can't open the file -> must be swallowed.
    return _ctx(tmp_path / "missing" / "deeper")


def _db_file(data_dir: Path) -> Path:
    return data_dir / "codee.db"


def test_round_trip_newest_first(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.record_run("skill-a", "cron", "sid-1", "succeeded",
                       started_at="2026-06-27T10:00:00+00:00",
                       ended_at="2026-06-27T12:00:00+00:00", main_context=ctx)
    runs_db.record_run("skill-b", "email", "sid-2", "failed", error="boom",
                       started_at="2026-06-27T11:00:00+00:00",
                       ended_at="2026-06-27T11:30:00+00:00", main_context=ctx)

    rows = runs_db.recent_runs(main_context=ctx)
    assert [r["skill_name"] for r in rows] == [
        "skill-a", "skill-b"]  # latest completion first
    assert rows[0]["ended_at"] == "2026-06-27T12:00:00+00:00"
    assert rows[1]["trigger_type"] == "email"
    assert rows[1]["status"] == "failed"
    assert rows[1]["error"] == "boom"
    assert rows[1]["session_id"] == "sid-2"


def test_empty_db_returns_empty_list(tmp_path):
    assert runs_db.recent_runs(main_context=_ctx(tmp_path)) == []


def test_limit_and_offset_page_through_runs(tmp_path):
    ctx = _ctx(tmp_path)
    for i in range(5):
        runs_db.record_run(f"skill-{i}", "cron", f"sid-{i}", "succeeded",
                           started_at=f"2026-06-27T1{i}:00:00+00:00", main_context=ctx)

    page1 = runs_db.recent_runs(2, main_context=ctx)
    page2 = runs_db.recent_runs(2, 2, main_context=ctx)
    page3 = runs_db.recent_runs(2, 4, main_context=ctx)

    assert [r["skill_name"] for r in page1] == ["skill-4", "skill-3"]
    assert [r["skill_name"] for r in page2] == ["skill-2", "skill-1"]
    assert [r["skill_name"] for r in page3] == ["skill-0"]
    assert runs_db.recent_runs(2, 5, main_context=ctx) == []


def test_search_matches_prompt_and_response_before_pagination(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.record_run("a", "cron", "sid-a", "succeeded",
                       message="Summarize invoices", response="Nothing relevant",
                       ended_at="2026-06-27T10:00:00+00:00", main_context=ctx)
    runs_db.record_run("b", "cron", "sid-b", "succeeded",
                       user_message="Unrelated prompt", response="Invoice summary ready",
                       ended_at="2026-06-27T11:00:00+00:00", main_context=ctx)
    runs_db.record_run("c", "cron", "sid-c", "succeeded",
                       message="Unrelated", response="No match",
                       ended_at="2026-06-27T12:00:00+00:00", main_context=ctx)

    rows = runs_db.recent_runs(1, search="invoice", main_context=ctx)
    assert [row["session_id"] for row in rows] == ["sid-b"]
    rows = runs_db.recent_runs(1, 1, search="invoice", main_context=ctx)
    assert [row["session_id"] for row in rows] == ["sid-a"]


def test_record_run_never_raises_on_bad_path(tmp_path):
    # An unopenable db path must be swallowed (FR-009).
    runs_db.record_run("skill", "cron", "sid", "succeeded",
                       main_context=_bad_ctx(tmp_path))


def test_main_context_is_required():
    # The whole module keys off main_context.data_dir; a missing context must fail
    # loudly at the call site instead of being swallowed as a logging miss.
    for call in (lambda: runs_db.record_run("s", "cron", "sid", "succeeded"),
                 lambda: runs_db.recent_runs(),
                 lambda: runs_db.start_job("sid", "m"),
                 lambda: runs_db.finish_job(1)):
        try:
            call()
        except TypeError:
            continue
        raise AssertionError(
            "main_context must be a required keyword argument")


# ---------------------------------------------------------------- counts() (US1)
def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def test_counts_total_and_last_24h(tmp_path):
    ctx = _ctx(tmp_path)
    # Two inside the 24h window, one well outside, one exactly at the boundary (excluded, strict >).
    runs_db.record_run("a", "cron", "s1", "succeeded",
                       started_at=_ago(1), main_context=ctx)
    runs_db.record_run("b", "cron", "s2", "succeeded",
                       started_at=_ago(23), main_context=ctx)
    runs_db.record_run("c", "cron", "s3", "succeeded",
                       started_at=_ago(48), main_context=ctx)
    assert runs_db.counts(ctx) == {"total": 3, "last_24h": 2}


def test_counts_empty_db_zeros(tmp_path):
    assert runs_db.counts(_ctx(tmp_path)) == {"total": 0, "last_24h": 0}


def test_counts_never_raises_on_bad_path(tmp_path):
    assert runs_db.counts(_bad_ctx(tmp_path)) == {"total": 0, "last_24h": 0}


def test_runs_by_hour_buckets(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.record_run("a", "cron", "s1", "succeeded",
                       started_at=_ago(2), main_context=ctx)
    runs_db.record_run("b", "cron", "s2", "succeeded",
                       started_at=_ago(2.1), main_context=ctx)
    runs_db.record_run("c", "cron", "s3", "succeeded",
                       started_at=_ago(48), main_context=ctx)  # out of window

    hourly = runs_db.runs_by_hour(ctx)
    assert len(hourly) == 24  # always 24 buckets
    # oldest-first: buckets are the last 24 hour labels in ascending time order
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    expected = [(now - timedelta(hours=h)).strftime("%H:00")
                for h in range(23, -1, -1)]
    assert [h["hour"] for h in hourly] == expected
    # 48h-old run excluded; the two ~2h-old runs counted
    assert sum(h["runs"] for h in hourly) == 2


def test_runs_by_hour_empty_and_bad_path(tmp_path):
    bad = _bad_ctx(tmp_path)
    assert all(h["runs"] == 0 for h in runs_db.runs_by_hour(bad))
    assert len(runs_db.runs_by_hour(bad)) == 24


# ---------------------------------------------------------------- message column (US2)
def test_message_round_trip(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.record_run("a", "cron", "s1", "succeeded",
                       message="hello", main_context=ctx)
    runs_db.record_run("b", "email", "s2", "succeeded",
                       message="", main_context=ctx)
    runs_db.record_run("c", "aws-sqs", "s3", "succeeded",
                       main_context=ctx)  # message defaults None
    by_skill = {r["skill_name"]: r["message"]
                for r in runs_db.recent_runs(main_context=ctx)}
    assert by_skill == {"a": "hello", "b": "", "c": None}


def test_response_round_trip(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.record_run("a", "cron", "s1", "succeeded", message="question",
                       user_message="full question", response="final answer",
                       main_context=ctx)

    run, = runs_db.recent_runs(main_context=ctx)
    assert run["user_message"] == "full question"
    assert run["response"] == "final answer"


def test_debug_logs_are_extracted_from_the_agent_response(tmp_path):
    from codee_agent_abstract.provider import AgentResponse

    ctx = _ctx(tmp_path)
    response = AgentResponse("final answer", "debug one\ndebug two\n")
    runs_db.record_run("a", "cron", "s1", "succeeded", response=response,
                       main_context=ctx)

    run, = runs_db.recent_runs(main_context=ctx)
    assert run["response"] == "final answer"
    assert run["debug_logs"] == "debug one\ndebug two\n"


# ---------------------------------------------------------------- active_jobs
def test_active_job_lifecycle(tmp_path):
    ctx = _ctx(tmp_path)
    jid = runs_db.start_job("sid-1", "/task-developer NIM-1", main_context=ctx)
    jobs = runs_db.active_jobs(ctx)
    assert len(jobs) == 1
    assert jobs[0]["session_id"] == "sid-1"
    assert jobs[0]["message"] == "/task-developer NIM-1"
    assert jobs[0]["elapsed"] >= 0

    runs_db.finish_job(jid, main_context=ctx)
    assert runs_db.active_jobs(ctx) == []


def test_active_job_records_agent_and_model(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.start_job("sid-1", "/task-developer NIM-1", agent="Codex",
                      model="gpt-5", main_context=ctx)
    job = runs_db.active_jobs(ctx)[0]
    assert job["agent"] == "Codex"
    assert job["model"] == "gpt-5"


def test_active_job_without_agent_or_model_reads_as_empty(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.start_job("sid-1", "/task-developer NIM-1", main_context=ctx)
    job = runs_db.active_jobs(ctx)[0]
    assert job["agent"] == ""
    assert job["model"] == ""


def test_active_jobs_migrates_a_db_without_the_agent_columns(tmp_path):
    """A dashboard row written before the columns existed still reads back."""
    ctx = _ctx(tmp_path)
    runs_db.init(ctx)
    with get_db_connection(ctx) as conn:
        conn.execute("DROP TABLE active_jobs")
        conn.execute("""CREATE TABLE active_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            message TEXT,
            started_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO active_jobs (session_id, message, started_at)"
                     " VALUES ('old', 'm', ?)", (_ago(0.01),))
    job = runs_db.active_jobs(ctx)[0]
    assert job["session_id"] == "old"
    assert (job["agent"], job["model"]) == ("", "")
    assert not runs_db.job_killed(job["id"], main_context=ctx)


def test_active_jobs_elapsed_and_order(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.start_job("young", "b", started_at=_ago(0.01), main_context=ctx)
    runs_db.start_job("old", "a", started_at=_ago(1), main_context=ctx)
    jobs = runs_db.active_jobs(ctx)
    assert [j["session_id"]
            for j in jobs] == ["young", "old"]  # youngest first
    assert jobs[1]["elapsed"] >= 3500  # ~1h old


def test_take_active_jobs_returns_and_purges_stale(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.start_job("s1", "m1", agent="Codex", model="gpt", task_key="T-1",
                      effort="high", context_tier="1m", main_context=ctx)
    killed = runs_db.start_job("s2", "m2", main_context=ctx)
    runs_db.set_job_pid(killed, 999999, main_context=ctx)
    with patch("os.killpg"):
        runs_db.kill_job(killed, main_context=ctx)
    [job] = runs_db.take_active_jobs(ctx)
    assert {key: job[key] for key in ("session_id", "message", "agent",
                                      "model", "task_key", "effort",
                                      "context_tier")} == {
        "session_id": "s1", "message": "m1", "agent": "Codex", "model": "gpt",
        "task_key": "T-1", "effort": "high", "context_tier": "1m"}
    assert runs_db.active_jobs(ctx) == []


def test_active_jobs_never_raise_on_bad_path(tmp_path):
    bad = _bad_ctx(tmp_path)
    assert runs_db.active_jobs(bad) == []
    assert runs_db.start_job("s", "m", main_context=bad) is None
    runs_db.finish_job(None, main_context=bad)  # no-op, no raise
    assert runs_db.take_active_jobs(bad) == []


def test_fmt_elapsed():
    assert runs_db.fmt_elapsed(45) == "45s"
    assert runs_db.fmt_elapsed(125) == "2m 5s"
    assert runs_db.fmt_elapsed(3700) == "1h 1m"


def test_migration_adds_run_detail_columns_without_data_loss(tmp_path):
    ctx = _ctx(tmp_path)
    # Build an old-schema DB (spec 001, no message column) with one row.
    with sqlite3.connect(_db_file(tmp_path)) as conn:
        conn.execute(
            """CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                skill_name TEXT NOT NULL, trigger_type TEXT NOT NULL,
                session_id TEXT NOT NULL, status TEXT NOT NULL,
                error TEXT, started_at TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO runs (skill_name, trigger_type, session_id, status, started_at)"
            " VALUES ('old', 'cron', 'sid-old', 'succeeded', '2026-06-27T10:00:00+00:00')"
        )

    runs_db.init(ctx)  # must not raise; must add the column
    rows = runs_db.recent_runs(main_context=ctx)
    assert len(rows) == 1
    assert rows[0]["skill_name"] == "old"
    assert rows[0]["message"] is None  # pre-feature row reads as NULL
    assert rows[0]["user_message"] is None
    assert rows[0]["response"] is None
    assert rows[0]["ended_at"] == rows[0]["started_at"]

    # New writes carry both details; the upgraded DB round-trips them.
    runs_db.record_run("new", "cron", "sid-new", "succeeded", message="m",
                       user_message="u", response="r", main_context=ctx)
    newest = runs_db.recent_runs(main_context=ctx)[0]
    assert (newest["message"], newest["user_message"], newest["response"]) == (
        "m", "u", "r")


# The agent Codee names a session for is not always the agent that runs under
# that name: Codex mints its own thread id and reports it back mid-run.

def test_set_job_session_repoints_a_live_job(tmp_path):
    ctx = _ctx(tmp_path)
    job_id = runs_db.start_job("codee-sid", "/do-it CORE-1", main_context=ctx)

    runs_db.set_job_session(job_id, "codex-thread", main_context=ctx)

    assert runs_db.active_jobs(main_context=ctx)[
        0]["session_id"] == "codex-thread"


def test_set_job_session_is_a_no_op_without_a_job(tmp_path):
    runs_db.set_job_session(None, "codex-thread", main_context=_ctx(tmp_path))


def test_set_job_session_never_raises_on_bad_path(tmp_path):
    runs_db.set_job_session(1, "codex-thread", main_context=_bad_ctx(tmp_path))


def test_a_noted_agent_session_is_what_the_run_records(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.note_agent_session("codee-sid", "codex-thread")

    runs_db.record_run("skill-a", "issue", "codee-sid", "succeeded",
                       main_context=ctx)

    assert runs_db.recent_runs(main_context=ctx)[
        0]["session_id"] == "codex-thread"


def test_the_note_is_consumed_so_a_later_run_keeps_its_own_id(tmp_path):
    ctx = _ctx(tmp_path)
    runs_db.note_agent_session("codee-sid", "codex-thread")
    runs_db.record_run("skill-a", "issue", "codee-sid", "succeeded",
                       main_context=ctx)

    runs_db.record_run("skill-b", "issue", "codee-sid", "succeeded",
                       main_context=ctx)

    assert [r["session_id"] for r in runs_db.recent_runs(main_context=ctx)] == [
        "codee-sid", "codex-thread"]


def test_an_agent_that_ran_under_the_given_id_notes_nothing(tmp_path):
    # Claude Code and Copilot are told which session to use, so there is no
    # second id and nothing to swap in.
    runs_db.note_agent_session("codee-sid", "codee-sid")
    runs_db.note_agent_session("codee-sid", "")

    assert runs_db.agent_session("codee-sid") == "codee-sid"


# ---------------------------------------------------------------- kill_job
def test_kill_job_marks_the_row_and_signals_the_agents_group(tmp_path):
    ctx = _ctx(tmp_path)
    jid = runs_db.start_job("sid-1", "/nightly", main_context=ctx)
    runs_db.set_job_pid(jid, 4242, main_context=ctx)

    with patch.object(runs_db.os, "killpg") as killpg:
        assert runs_db.kill_job(jid, main_context=ctx)

    killpg.assert_called_once_with(4242, signal.SIGTERM)
    assert runs_db.job_killed(jid, main_context=ctx)


def test_kill_job_falls_back_to_the_agent_when_it_leads_no_group(tmp_path):
    ctx = _ctx(tmp_path)
    jid = runs_db.start_job("sid-1", "/nightly", main_context=ctx)
    runs_db.set_job_pid(jid, 4242, main_context=ctx)

    with patch.object(runs_db.os, "killpg", side_effect=ProcessLookupError), \
            patch.object(runs_db.os, "kill") as kill:
        assert runs_db.kill_job(jid, main_context=ctx)

    kill.assert_called_once_with(4242, signal.SIGTERM)


def test_kill_job_before_the_agent_spawned_only_marks_the_row(tmp_path):
    ctx = _ctx(tmp_path)
    jid = runs_db.start_job("sid-1", "/nightly", main_context=ctx)

    with patch.object(runs_db.os, "killpg") as killpg:
        assert runs_db.kill_job(jid, main_context=ctx)

    killpg.assert_not_called()
    assert runs_db.job_killed(jid, main_context=ctx)


def test_kill_job_on_a_finished_job_reports_it_gone(tmp_path):
    ctx = _ctx(tmp_path)
    jid = runs_db.start_job("sid-1", "/nightly", main_context=ctx)
    runs_db.finish_job(jid, main_context=ctx)

    assert not runs_db.kill_job(jid, main_context=ctx)
