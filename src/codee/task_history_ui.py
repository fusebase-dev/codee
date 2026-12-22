"""The page Task history of the admin UI: the path of one task.

It shows only what the executor saved in ``codee.db``, see ``lib.task_history``.
It sends no request to the tasks provider.
"""
import asyncio
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import quote

import reflex as rx
from pydantic import BaseModel
from reflex.components.el import Div
from reflex.components.react_router import ReactRouterLink
from reflex_base.utils.imports import ImportVar
from reflex_base.vars import VarData
from reflex_base.vars.base import Var
from reflex_base.vars.function import FunctionStringVar

from codee.admin_service import AdminService
from codee.lib import task_history
from codee.lib.task_history import SavedPath, TaskRun
from codee.lib.task_path import (
    Row, Step, Subtask, TaskPath, Workflow, build_path)
from codee_tasks_abstract.history import TaskComment
from codee.tasks_providers import TASKS_PROVIDERS
from codee_main_context.logging import get_logger

log = get_logger(__name__)

TASK_HISTORY_ROUTE = "/task-history"
# Wait time between two looks into the database, in seconds.
FOLLOW_INTERVAL = 3
# A longer path shows its last rows, and a button for the earlier ones.
ROWS = 20
# A path with more rows has the button "Go to the current step".
ROWS_ON_SCREEN = 8
# A step with more runs shows their number, and only the newest in its details.
MANY_RUNS = 10
# The executor checks each minute. After this time, the check does not work.
CHECK_IS_OLD = timedelta(minutes=5)

SCRIPT = rx.asset("codee_task_history.js", shared=True)
STYLES = rx.asset("codee_task_history.css", shared=True)

_service = AdminService()


class PathStep(BaseModel):
    """One box of the path."""

    id: str
    status: str
    at: str
    author: str
    by_codee: bool
    # The place of the box, and how many columns its arrow passes.
    column: int
    skipped: int
    is_first: bool
    waits: bool
    is_current: bool
    is_live: bool
    # "240 runs", empty for a small number.
    runs: str
    # "1 failed run"
    failed: str
    # The price of the runs that started here, "$1.20"; empty if none.
    cost: str
    # What is before and after the time in the details: "Moved here by Anna on"
    # and ". Stayed 2 h."
    before: str
    after: str


class PathLine(BaseModel):
    """A return or a Blocked period, between two rows."""

    # Empty if the row has no line.
    id: str = ""
    title: str = ""
    from_status: str = ""
    to_status: str = ""
    author: str = ""
    by_codee: bool = False
    at: str = ""
    reason: str = ""
    is_blocked: bool = False
    is_current: bool = False
    # The columns that the line connects.
    from_column: int = 0
    to_column: int = 0
    # As in a step.
    before: str = ""
    after: str = ""


class PathRow(BaseModel):
    id: int
    line: PathLine
    steps: list[PathStep]


class PathColumn(BaseModel):
    status: str
    # "3 times", empty for one visit.
    visits: str
    time: str
    # The price of the runs in this status, empty if none.
    cost: str


class PathSubtask(BaseModel):
    key: str
    title: str
    url: str
    status: str
    color: str
    # "2 returns", empty for none.
    returns: str
    updated: str


class DetailComment(BaseModel):
    id: str = ""
    # Empty for the answer of a run.
    author: str = ""
    by_codee: bool = False
    at: str = ""
    # Markdown
    body: str = ""


class DetailSubtask(BaseModel):
    key: str
    title: str
    url: str
    what: str


class DetailRun(BaseModel):
    # 0 while the agent works: there is no run info yet.
    id: int
    skill: str
    status: str
    at: str
    duration: str
    # "$0.85", empty while it works or if the price is not known.
    cost: str
    error: str
    session_url: str


class EarlierRuns(BaseModel):
    """One line for all runs of a step before the newest ones."""

    # "230 earlier runs", empty if there are none.
    count: str = ""
    # "226 succeeded · 4 failed"
    results: str = ""
    start: str = ""
    end: str = ""
    url: str = ""


class Details(BaseModel):
    """The long texts of the open step or line."""

    # The id of the step or line.
    id: str = ""
    # What to say if there is no comment with the reason.
    reason_note: str = ""
    reason: DetailComment = DetailComment()
    subtasks: list[DetailSubtask] = []
    comments: list[DetailComment] = []
    earlier_runs: EarlierRuns = EarlierRuns()
    runs: list[DetailRun] = []


class TaskHead(BaseModel):
    type: str = ""
    title: str = ""
    status: str = ""
    is_done: bool = False
    is_live: bool = False
    parent: str = ""
    # The history of the parent, or the parent in the tasks provider.
    parent_url: str = ""
    parent_is_saved: bool = False


class TaskNumbers(BaseModel):
    returns: str = ""
    # "In progress 3"
    returned_from: list[str] = []
    time_label: str = ""
    time: str = ""
    started: str = ""
    waited: str = ""
    runs: str = ""
    work: str = ""
    failed: str = ""
    cost: str = ""
    # "3 runs without a price"
    unpriced: str = ""


class TaskHistoryState(rx.State):
    # The task that the values below are for.
    key: str = ""
    # "not_saved": the executor saves the path soon. "not_in_provider": the
    # tasks provider does not have the task, and there is no copy.
    found: Literal["path", "not_saved", "not_in_provider", "nothing"] = "nothing"
    provider: str = ""
    # The period of the settings, for the text of a deleted history.
    history_days: int = 365
    url: str = ""
    # When the executor last looked for changes, empty if it never did.
    checked_at: str = ""
    # "1 min ago", empty if the check is old.
    check_age: str = ""
    head: TaskHead = TaskHead()
    numbers: TaskNumbers = TaskNumbers()
    columns: list[PathColumn] = []
    rows: list[PathRow] = []
    # Also the returns in the rows that are not shown.
    returns: list[PathLine] = []
    returns_only: bool = False
    subtasks: list[PathSubtask] = []
    # How many rows are not shown. It does not change while the page is open,
    # so that a new row does not hide the one that the user reads.
    earlier_rows: int = 0
    # The id of the step or line with open details.
    open: str = ""
    # They come shortly after ``open``, so compare the ids.
    details: Details = Details()
    _watch: int = 0

    @rx.var
    def is_read(self) -> bool:
        """False while the values are for the task that was open before."""
        return self.key == self.router.url.query_parameters.get("key", "")

    @rx.event(background=True)
    async def follow(self) -> None:
        """Show the task of the address, and keep it live.

        An earlier loop of the same tab then ends, and its last read is not used.
        """
        from codee.admin import app  # admin imports this module

        async with self:
            self._watch += 1
            watch = self._watch
            key = self.router.url.query_parameters.get("key", "")
            # The same task after a cut connection stays as it is.
            is_same = self.is_read and self.found == "path"
            if not is_same:
                self.open = ""
                self.returns_only = False
            reader = _Reader(key, self.earlier_rows if is_same else None,
                             self.open)
        while True:
            view: dict[str, Any] = {}
            try:
                view = await asyncio.to_thread(reader.read,
                                               datetime.now(timezone.utc))
            except Exception:
                # One failed read must not end the loop.
                log.exception("Cannot read the history of %s", key)
            async with self:
                # A later visit reads now, or a different page is open.
                if (self._watch != watch or self.router.url.path.rstrip("/")
                        != TASK_HISTORY_ROUTE):
                    return
                # The tab is closed. After a cut connection, Reflex connects
                # again and runs on_load.
                if (self.router.session.client_token
                        not in app.event_namespace.token_to_sid):
                    return
                for name, value in view.items():
                    # Reflex sends each assigned value, also when it is equal.
                    if getattr(self, name) != value:
                        setattr(self, name, value)
            await asyncio.sleep(FOLLOW_INTERVAL)

    @rx.event
    def open_task(self, form: dict[str, Any]) -> Any:
        """Open the task whose key a person wrote or pasted."""
        key = "".join(form["key"].split()).upper()
        if key:
            return rx.redirect(history_url(key))

    @rx.event
    def toggle(self, entry_id: str) -> Any:
        self.open = "" if self.open == entry_id else entry_id
        if self.open:
            return TaskHistoryState.follow  # it reads the details

    @rx.event
    def show_returns_only(self, returns_only: bool) -> None:
        self.returns_only = returns_only
        self.open = ""

    @rx.event
    def show_earlier_rows(self) -> Any:
        self.earlier_rows = 0
        return TaskHistoryState.follow


class _Reader:
    """Reads one task, and builds its path only if something changed."""

    def __init__(self, key: str, earlier_rows: int | None,
                 open_id: str = "") -> None:
        self._key = key
        self._earlier_rows = earlier_rows
        self._open_id = open_id
        self._workflow: Workflow | None = None
        self._saved: SavedPath | None = None
        self._built_at = datetime.min.replace(tzinfo=timezone.utc)

    def read(self, now: datetime) -> dict[str, Any]:
        """The values of ``TaskHistoryState`` that can be different now."""
        view = {"key": self._key}
        saved = task_history.read_path(_service.context, self._key)
        # An empty row: the tasks provider does not have the task.
        if saved is None or not saved.task.updated:
            if saved:
                found = "not_in_provider"
            elif task_history.task_runs(_service.context, self._key):
                found = "not_saved"
            else:
                found = "nothing"
            return view | {"found": found, "provider": _provider(),
                           "history_days": _service.load_settings().history_days}
        view |= {"found": "path", **_check(now)}
        # The times on the page are in minutes.
        if (saved == self._saved
                and now - self._built_at < timedelta(minutes=1)):
            return view
        if self._workflow is None:
            # Reads all skills, so only once for each visit.
            self._workflow = _service.task_workflow(saved)
        path = build_path(saved, self._workflow, now)
        # A changed workflow can give less rows than before.
        most = max(0, len(path.rows) - ROWS)
        self._earlier_rows = (most if self._earlier_rows is None
                              else min(self._earlier_rows, most))
        view |= _path_view(saved, path, self._earlier_rows)
        if self._open_id:
            view["details"] = _read_details(saved, path, self._open_id, now)
        self._saved, self._built_at = saved, now
        return view


def _check(now: datetime) -> dict[str, str]:
    checked_at = task_history.last_check(_service.context) or ""
    age = ""
    if checked_at:
        passed = now - datetime.fromisoformat(checked_at)
        if passed < CHECK_IS_OLD:
            age = f"{max(1, passed // timedelta(minutes=1))} min ago"
    return {"checked_at": checked_at, "check_age": age}


def _provider() -> str:
    # From the file: the settings of _service do not change when the user
    # saves the Settings page.
    settings = _service.load_settings()
    return TASKS_PROVIDERS[settings.tasks_provider].DISPLAY_NAME


def _path_view(saved: SavedPath, path: TaskPath,
               earlier_rows: int) -> dict[str, Any]:
    provider = _provider()
    task_url = _service.task_url()
    places = {column.status.casefold(): place
              for place, column in enumerate(path.columns)}
    rows = [_row(row, path, places) for row in path.rows]
    returns = [row.line for row in rows if row.line.id and not row.line.is_blocked]
    rows = rows[earlier_rows:]
    if earlier_rows:
        rows[0].line = PathLine()  # it starts in a row that is not shown
    return {
        "provider": provider,
        "url": task_url(saved.task.key),
        "head": _head(saved, path, task_url),
        "numbers": _numbers(path),
        "columns": [PathColumn(
            status=column.status, time=_duration(column.seconds),
            visits=f"{column.visits} times" if column.visits > 1 else "",
            cost=_price(column.cost_usd))
            for column in path.columns],
        "rows": rows,
        "returns": returns,
        "subtasks": [_subtask(subtask) for subtask in path.subtasks],
        "earlier_rows": earlier_rows,
    }


def _head(saved: SavedPath, path: TaskPath,
          task_url: Callable[[str], str]) -> TaskHead:
    task, current = saved.task, path.steps[-1]
    parent_is_saved = bool(saved.parent_type)
    return TaskHead(
        type=task.type, title=task.title, status=current.status,
        is_done=path.is_done, is_live=current.live,
        parent=f"{task.parent_key} {task.parent_title}".strip(),
        parent_is_saved=parent_is_saved,
        parent_url=(history_url(task.parent_key) if parent_is_saved
                    else task_url(task.parent_key)))


def _numbers(path: TaskPath) -> TaskNumbers:
    return TaskNumbers(
        returns=f"{len(path.returns):,}",
        returned_from=[f"{status} {count}"
                       for status, count in path.returned_from],
        time_label="Total time" if path.is_done else "Time since start",
        time=_duration(path.seconds), started=path.steps[0].at,
        waited=(_duration(path.waited_seconds)
                if path.waited_seconds >= 60 else ""),
        runs=f"{len(path.runs):,}", work=_duration(path.work_seconds),
        failed=f"{path.failed_runs:,} failed" if path.failed_runs else "",
        cost=_price(path.cost_usd) or "$0.00",
        unpriced=(_count(path.unpriced_runs, "run") + " without a price"
                  if path.unpriced_runs else ""))


def _row(row: Row, path: TaskPath, places: dict[str, int]) -> PathRow:
    line = _line(row, path, places) if row.start else PathLine()
    steps = []
    for step in row.steps:
        column = places[step.status.casefold()]
        steps.append(_step(step, column, steps[-1].column if steps else None))
    first = row.start or row.steps[0]
    return PathRow(id=first.position, line=line, steps=steps)


def _step(step: Step, column: int, previous_column: int | None) -> PathStep:
    is_first = previous_column is None
    return PathStep(
        id=f"step-{step.position}", status=step.status, at=step.at,
        author=step.author, by_codee=step.by_codee, column=column,
        skipped=0 if is_first else column - previous_column - 1,
        is_first=is_first, waits=step.waits, is_current=step.left is None,
        is_live=step.live,
        runs=(_count(len(step.runs), "run")
              if len(step.runs) > MANY_RUNS else ""),
        failed=(_count(step.failed_runs, "failed run")
                if step.failed_runs else ""),
        cost=_price(step.cost_usd),
        before=_moved_here(step), after=_stay(step))


def _line(row: Row, path: TaskPath, places: dict[str, int]) -> PathLine:
    step = row.start
    # A task can start in Blocked, and be there now.
    previous = path.steps[step.position - 1] if step.position else None
    from_column = places.get(previous.status.casefold(), 0) if previous else 0
    to_column = places[row.steps[0].status.casefold()] if row.steps else 0
    if step.is_blocked:
        title = ("Blocked now" if step.left is None
                 else f"Blocked for {_duration(step.seconds)}")
        before, after = _moved_here(step), _stay(step)
    else:
        title = f"Returned to {step.status}"
        before = (f"{step.author} moved it from {previous.status} to "
                  f"{step.status} on")
        after = f", after {_duration(previous.seconds)}."
    return PathLine(
        id=f"line-{step.position}", title=title,
        from_status=previous.status if previous else "", to_status=step.status,
        author=step.author, by_codee=step.by_codee, at=step.at,
        reason=step.reason.text, is_blocked=step.is_blocked,
        is_current=step.is_blocked and step.left is None,
        from_column=from_column, to_column=to_column, before=before, after=after)


def _subtask(subtask: Subtask) -> PathSubtask:
    return PathSubtask(
        key=subtask.key, title=subtask.title, url=history_url(subtask.key),
        status=subtask.status, updated=subtask.updated,
        color=("green" if subtask.is_done
               else "amber" if subtask.waits else "blue"),
        returns=_count(subtask.returns, "return") if subtask.returns else "")


def _read_details(saved: SavedPath, path: TaskPath, entry_id: str,
                  now: datetime) -> Details:
    kind, _, position = entry_id.partition("-")
    step = next((step for step in path.steps
                 if str(step.position) == position), None)
    reason = step.reason if step and kind == "line" else None
    if step is None or (kind == "line" and reason is None):
        return Details()
    subtasks = step.subtasks
    if reason and step.position:
        previous = path.steps[step.position - 1]
        if step.is_return:
            # The step that the return ended tells why.
            step, subtasks = previous, previous.subtasks
        elif reason.kind == "subtasks":
            subtasks = previous.subtasks + subtasks

    comments = [comment for comment in (step.arrival, *step.comments) if comment]
    # It can be in a different step: after the return, or before Blocked.
    main = [comment for other in path.steps for comment in other.comments
            if reason and comment.id == reason.comment_id]
    runs = step.runs[-MANY_RUNS:]
    run_ids = [run.id for run in runs if run.id is not None]
    if reason and reason.run_id is not None:
        run_ids.append(reason.run_id)
    texts = task_history.read_step(
        _service.context, saved.task.key,
        [comment.id for comment in comments + main], run_ids)
    bodies = {comment.id: comment.body for comment in texts.comments}
    rows = {row["id"]: row for row in texts.runs}

    details = Details(
        id=entry_id,
        subtasks=[DetailSubtask(key=change.key, title=change.title,
                                url=history_url(change.key), what=change.what)
                  for change in subtasks],
        comments=[_detail_comment(comment, bodies) for comment in comments
                  if comment not in main],
        earlier_runs=_earlier_runs(saved, step.runs[:-MANY_RUNS]),
        runs=[_detail_run(run, rows, now) for run in runs])
    if main:
        details.reason = _detail_comment(main[0], bodies)
    elif reason and reason.kind == "answer":
        details.reason_note = ("No comment on this task. This is the answer of "
                               "the Codee run:")
        answer = rows.get(reason.run_id, {}).get("response")
        details.reason = DetailComment(body=answer or reason.text)
    elif reason and reason.kind == "subtasks":
        author = path.steps[int(position)].author
        details.reason_note = (f"{author} wrote no comment. The subtasks below "
                               "changed just before this move.")
    elif reason:
        details.reason_note = reason.text
    return details


def _detail_comment(comment: TaskComment, bodies: dict[str, str]) -> DetailComment:
    return DetailComment(
        id=comment.id, author=comment.author, by_codee=bool(comment.is_codee),
        at=comment.at, body=bodies.get(comment.id, comment.summary))


def _detail_run(run: TaskRun, rows: dict[int, dict], now: datetime) -> DetailRun:
    end = datetime.fromisoformat(run.ended_at) if run.ended_at else now
    seconds = (end - datetime.fromisoformat(run.started_at)).total_seconds()
    viewer = _service.session_viewer if run.session_id else ""
    return DetailRun(
        id=run.id or 0, skill=run.skill_name, status=run.status,
        at=run.started_at, duration=_duration(max(0, seconds)),
        cost=_price(run.cost_usd),
        error=rows.get(run.id, {}).get("error") or "",
        session_url=viewer.format(session_id=run.session_id))


def _earlier_runs(saved: SavedPath, runs: list[TaskRun]) -> EarlierRuns:
    if not runs:
        return EarlierRuns()
    results = Counter(run.status for run in runs)
    shown = ["succeeded", "failed"] + (["killed"] if results["killed"] else [])
    # The runs of a subtask are mostly the runs of its parent.
    key = (saved.task.parent_key if runs[-1] in saved.parent_runs
           else saved.task.key)
    return EarlierRuns(
        count=_count(len(runs), "earlier run"),
        results=" · ".join(f"{results[status]:,} {status}" for status in shown),
        start=runs[0].started_at, end=runs[-1].ended_at or runs[-1].started_at,
        url=runs_url(key))


def _moved_here(step: Step) -> str:
    return f"{'Moved here' if step.position else 'Created'} by {step.author} on"


def _stay(step: Step) -> str:
    time = _duration(step.seconds)
    return f". Here for {time} now." if step.left is None else f". Stayed {time}."


def _duration(seconds: float) -> str:
    """The two largest parts of a time: "2 d 3 h", "3 h 5 min", "5 min"."""
    minutes = int(seconds // 60)
    if minutes == 0:
        return "< 1 min" if seconds else "0 min"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [(days, "d"), (hours, "h"), (0 if days else minutes, "min")]
    return " ".join(f"{amount} {unit}" for amount, unit in parts if amount)


def _price(usd: float | None) -> str:
    """"$1.20", empty for no price or for zero."""
    return f"${usd:,.2f}" if usd else ""


def _count(number: int, one: str) -> str:
    return f"{number:,} {one}{'' if number == 1 else 's'}"


def history_url(key: str) -> str:
    return f"{TASK_HISTORY_ROUTE}?key={quote(key, safe='')}"


def runs_url(search: str) -> str:
    """The page Runs with this search."""
    return f"/runs?search={quote(search, safe='')}" if search else "/runs"


def _script(name: str) -> FunctionStringVar:
    """A function of codee_task_history.js."""
    return FunctionStringVar.create(name, _var_data=VarData(
        imports={SCRIPT.importable_path: [ImportVar(tag=name)]}))


def _encoded(text: Var[str]) -> Var[str]:
    return FunctionStringVar.create("encodeURIComponent").call(text).to(str)


def _time(at: Var) -> Var[str]:
    return _script("localTime").call(at).to(str)


def _who(author: Var[str], by_codee: Var[bool]) -> rx.Component:
    return rx.el.span(
        rx.cond(by_codee, rx.icon("bot", size=12), rx.icon("user", size=12)),
        rx.el.span(author), class_name="th-who")


def _live_dot() -> rx.Component:
    return rx.el.span(class_name="th-live")


def _page_head() -> rx.Component:
    head = TaskHistoryState.head
    return rx.el.header(
        rx.el.div(
            rx.el.div(
                rx.el.span(TaskHistoryState.key, class_name="th-key"),
                rx.badge(head.type, variant="outline", color_scheme="gray"),
                rx.badge(rx.cond(head.is_live, _live_dot()), head.status,
                         color_scheme=rx.cond(head.is_done, "green", "blue")),
                class_name="th-task-line"),
            rx.el.h1(head.title),
            rx.cond(head.parent != "", rx.el.div(
                "Part of ",
                rx.cond(head.parent_url != "",
                        rx.link(head.parent, href=head.parent_url,
                                is_external=~head.parent_is_saved),
                        head.parent),
                class_name="th-note")),
            class_name="th-head-main"),
        rx.el.div(
            rx.cond(TaskHistoryState.url != "", rx.link(
                rx.icon("external-link", size=14),
                f"Open in {TaskHistoryState.provider}",
                href=TaskHistoryState.url, is_external=True,
                class_name="th-open")),
            rx.cond(TaskHistoryState.checked_at != "", rx.el.div(
                "Last check ",
                rx.cond(TaskHistoryState.check_age != "",
                        TaskHistoryState.check_age,
                        _time(TaskHistoryState.checked_at)),
                title=f"Codee checks {TaskHistoryState.provider} each minute "
                      "and saves new moves and comments.",
                class_name="th-note")),
            class_name="th-actions"),
        class_name="th-head")


def _number(label: Var | str, value: Var, *note: Any) -> rx.Component:
    return rx.el.div(rx.el.div(label), rx.el.strong(value),
                     rx.el.div(*note, class_name="th-note"),
                     class_name="th-card th-number")


def _numbers_row() -> rx.Component:
    numbers = TaskHistoryState.numbers
    return rx.el.div(
        _number("Returns", numbers.returns, rx.cond(
            numbers.returned_from.length() > 0,
            rx.fragment("From ", rx.foreach(
                numbers.returned_from,
                lambda status: rx.el.span(status, class_name="th-part"))),
            "It was never returned.")),
        _number(numbers.time_label, numbers.time,
                rx.el.span("Started ", _time(numbers.started),
                           class_name="th-part"),
                rx.cond(numbers.waited != "", rx.el.span(
                    f"waited for a person {numbers.waited}",
                    class_name="th-part"))),
        _number("Codee runs", numbers.runs,
                rx.el.span(f"{numbers.work} of work", class_name="th-part"),
                rx.cond(numbers.failed != "", rx.el.span(
                    numbers.failed, class_name="th-part th-failed"))),
        _number("Price of tokens", numbers.cost,
                rx.el.span("API price of the tokens of Codee runs",
                           class_name="th-part"),
                rx.cond(numbers.unpriced != "", rx.el.span(
                    numbers.unpriced, class_name="th-part"))),
        class_name="th-numbers")


def _markdown(text: Var[str]) -> rx.Component:
    """Text of other people: HTML in it stays text, and "$" is not math."""
    return rx.el.div(rx.markdown(text, use_raw=False, use_math=False,
                                 use_katex=False), class_name="th-markdown")


def _comment(comment: Var[DetailComment]) -> rx.Component:
    return rx.el.article(
        rx.cond(comment.author != "", rx.el.div(
            _who(comment.author, comment.by_codee),
            rx.el.span(_time(comment.at), class_name="th-note"),
            class_name="th-comment-head")),
        _markdown(comment.body), key=comment.id, class_name="th-box")


def _changed_subtask(subtask: Var[DetailSubtask]) -> rx.Component:
    return rx.link(
        rx.el.div(rx.el.b(subtask.key), " ", subtask.title,
                  rx.el.div(subtask.what, class_name="th-note"),
                  class_name="th-box-main"),
        rx.icon("arrow-right", size=15),
        href=subtask.url, class_name="th-box th-box-line")


def _earlier_runs_line() -> rx.Component:
    runs = TaskHistoryState.details.earlier_runs
    return rx.link(
        rx.el.div(rx.el.b(runs.count), rx.el.div(
            f"{runs.results} · {_time(runs.start)} to {_time(runs.end)}",
            class_name="th-note"), class_name="th-box-main"),
        rx.el.span("See them in Runs"), rx.icon("arrow-right", size=15),
        href=runs.url, class_name="th-box th-box-line")


def _run(run: Var[DetailRun], open_run: Any) -> rx.Component:
    return rx.el.div(
        rx.el.div(
            rx.el.b(run.skill), " ",
            rx.badge(run.status, color_scheme=rx.match(
                run.status, ("succeeded", "green"), ("running", "blue"),
                ("killed", "gray"), "red")),
            rx.el.div(f"{_time(run.at)} · {run.duration}",
                      rx.cond(run.cost != "", f" · {run.cost}", ""),
                      class_name="th-note"),
            rx.cond(run.error != "", rx.el.div(
                run.error, class_name="th-run-error")),
            class_name="th-box-main"),
        rx.cond(run.id > 0, rx.button(
            rx.icon("info", size=14), "Run info", variant="soft", size="1",
            on_click=open_run(run.id))),
        rx.cond(run.session_url != "", rx.link(
            rx.icon("external-link", size=16), href=run.session_url,
            is_external=True, aria_label="View session", title="View session",
            class_name="th-session")),
        key=run.at, class_name="th-box th-box-line")


def _part(title: Var | str, *content: Any) -> rx.Component:
    return rx.el.div(rx.el.h4(title), *content, class_name="th-detail-part")


def _detail_parts(open_run: Any) -> rx.Component:
    details = TaskHistoryState.details
    has_comments = details.comments.length() > 0
    has_runs = details.runs.length() > 0
    has_subtasks = details.subtasks.length() > 0
    has_reason = (details.reason_note != "") | (details.reason.body != "")
    return rx.fragment(
        rx.cond(details.reason_note != "", rx.el.p(details.reason_note)),
        rx.cond(details.reason.body != "", _comment(details.reason)),
        rx.cond(has_subtasks, _part(
            "Subtasks that changed in this step",
            rx.foreach(details.subtasks, _changed_subtask))),
        rx.cond(has_comments, _part(
            rx.cond(details.reason.author != "", "Other comments in this step",
                    "Comments"),
            rx.foreach(details.comments, _comment))),
        rx.cond(has_runs, _part(
            "Codee runs in this step",
            rx.cond(details.earlier_runs.count != "", _earlier_runs_line()),
            rx.foreach(details.runs, lambda run: _run(run, open_run)))),
        rx.cond(has_reason | has_subtasks | has_comments | has_runs,
                rx.fragment(),
                rx.el.p("No comments and no Codee runs in this step.")))


def _is_open(entry: Var) -> Var[bool]:
    return ((TaskHistoryState.open == entry.id)
            & (TaskHistoryState.details.id == entry.id))


def _details(title: Var | str, entry: Var, open_run: Any,
             class_name: Var | str = "") -> rx.Component:
    """What opens below a step or a line."""
    return rx.el.section(
        rx.el.header(
            rx.el.div(
                rx.el.h3(title),
                rx.el.p(f"{entry.before} {_time(entry.at)}{entry.after}",
                        class_name="th-note")),
            rx.icon_button(rx.icon("x", size=16), variant="ghost",
                           color_scheme="gray", aria_label="Close details",
                           custom_attrs={"onClick": _script("closeDetails")})),
        _detail_parts(open_run),
        aria_label=title, class_name=f"th-details {class_name}")


def _step_box(step: Var[PathStep]) -> rx.Component:
    label = (
        f"{step.status}, {_time(step.at)}, {step.author}"
        f"{rx.cond(step.runs != '', f', {step.runs}', '')}"
        f"{rx.cond(step.failed != '', f', {step.failed}', '')}"
        f"{rx.cond(step.cost != '', f', {step.cost}', '')}"
        f"{rx.cond(step.is_current, ', current status', '')}")
    return rx.el.li(
        rx.el.button(
            rx.el.span(step.status, class_name="th-step-status"),
            rx.el.span(
                rx.el.span(_time(step.at)),
                rx.cond(step.failed != "", rx.icon(
                    "circle-alert", size=12, class_name="th-failed")),
                class_name="th-step-line"),
            rx.el.span(
                _who(step.author, step.by_codee),
                rx.cond(step.runs != "", rx.el.span(
                    step.runs, class_name="th-many")),
                rx.cond(step.cost != "", rx.el.span(
                    step.cost, class_name="th-cost")),
                rx.cond(step.is_current, rx.el.span(
                    rx.cond(step.is_live, _live_dot()), "Now",
                    class_name="th-now")),
                class_name="th-step-line"),
            type="button",
            id=rx.cond(step.is_current, "th-current", step.id),
            on_click=TaskHistoryState.toggle(step.id),
            aria_expanded=TaskHistoryState.open == step.id,
            aria_label=label, title=f"{step.status}{step.after}",
            class_name=f"th-step {rx.cond(step.waits, 'is-human', '')} "
                       f"{rx.cond(step.is_current, 'is-current', '')}"),
        key=step.id,
        style={"--column": step.column + 1, "--skipped": step.skipped},
        class_name=rx.cond(step.is_first, "th-cell", rx.cond(
            step.by_codee, "th-cell by-codee", "th-cell by-person")))


def _line_details(line: Var[PathLine], open_run: Any) -> rx.Component:
    return rx.cond(_is_open(line), _details(
        rx.cond(line.is_blocked, "Why it was blocked", "Why it was returned"),
        line, open_run, class_name="is-line"))


def _line_box(row: Var[PathRow], open_run: Any) -> rx.Component:
    line = row.line
    return rx.el.li(
        rx.el.button(
            rx.cond(line.is_blocked, rx.icon("pause", size=15),
                    rx.icon("undo-2", size=15)),
            rx.el.span(
                rx.el.span(rx.el.b(line.title),
                           f" by {line.author} · {_time(line.at)}"),
                rx.el.span(line.reason, class_name="th-why"),
                class_name="th-line-text"),
            rx.icon("chevron-down", size=16, class_name="th-chevron"),
            type="button",
            id=rx.cond(line.is_current, "th-current", line.id),
            on_click=TaskHistoryState.toggle(line.id),
            aria_expanded=TaskHistoryState.open == line.id,
            class_name="th-line"),
        _line_details(line, open_run),
        rx.cond(row.steps.length() > 0, rx.el.i(class_name="th-tip")),
        style={"--from": line.from_column, "--to": line.to_column},
        class_name=f"th-line-row {rx.cond(line.is_blocked, 'is-blocked', '')} "
                   f"{rx.cond(row.steps.length() > 0, '', 'is-last')}")


def _path_row(row: Var[PathRow], open_run: Any) -> rx.Component:
    return rx.fragment(
        rx.cond(row.line.id != "", _line_box(row, open_run)),
        rx.cond(row.steps.length() > 0, rx.el.li(
            rx.el.ol(rx.foreach(row.steps, _step_box), class_name="th-steps"))),
        rx.foreach(row.steps, lambda step: rx.cond(
            _is_open(step),
            rx.el.li(_details(step.status, step, open_run), key=step.id))),
        key=row.id)


def _column_name(column: Var[PathColumn]) -> rx.Component:
    return rx.el.div(
        rx.el.b(column.status),
        rx.el.span(rx.cond(column.visits != "", rx.el.span(column.visits)),
                   rx.el.span(column.time),
                   rx.cond(column.cost != "", rx.el.span(column.cost))),
        key=column.status, class_name="th-column")


def _legend() -> rx.Component:
    return rx.el.div(
        rx.el.span(rx.el.i(class_name="by-codee"), "moved by Codee"),
        rx.el.span(rx.el.i(class_name="by-person"), "moved by a person"),
        rx.el.span(rx.el.i(class_name="is-return"), "returned"),
        rx.el.span(rx.el.i(class_name="is-human"), "waited for a person"),
        rx.el.span("Click a step or a return to read the details."),
        class_name="th-legend")


def _return(line: Var[PathLine], index: Var[int], open_run: Any) -> rx.Component:
    return rx.el.li(
        rx.el.button(
            rx.el.span(index + 1, class_name="th-return-number"),
            rx.el.span(
                rx.el.span(rx.el.b(line.from_status),
                           rx.icon("arrow-right", size=13, aria_label="to"),
                           rx.el.b(line.to_status), class_name="th-return-move"),
                rx.el.span(line.reason, class_name="th-return-why"),
                rx.el.span(_who(line.author, line.by_codee), _time(line.at),
                           class_name="th-return-who"),
                class_name="th-return-text"),
            rx.icon("chevron-down", size=16, class_name="th-chevron"),
            type="button", id=line.id,
            on_click=TaskHistoryState.toggle(line.id),
            aria_expanded=TaskHistoryState.open == line.id,
            class_name="th-return"),
        _line_details(line, open_run), key=line.id)


def _switch() -> rx.Component:
    """Full path, or only the returns."""
    returns_only = TaskHistoryState.returns_only
    return rx.el.div(
        rx.el.button("Full path", type="button", aria_pressed=~returns_only,
                     on_click=TaskHistoryState.show_returns_only(False)),
        rx.el.button("Returns only ",
                     rx.el.span(TaskHistoryState.returns.length()),
                     type="button", aria_pressed=returns_only,
                     on_click=TaskHistoryState.show_returns_only(True)),
        role="group", aria_label="What to show", class_name="th-switch")


def _path(open_run: Any) -> rx.Component:
    rows, returns = TaskHistoryState.rows, TaskHistoryState.returns
    has_returns = returns.length() > 0
    returns_only = TaskHistoryState.returns_only & has_returns
    is_long = TaskHistoryState.earlier_rows + rows.length() > ROWS_ON_SCREEN
    return rx.el.section(
        rx.el.div(
            rx.el.h2("Path"),
            rx.cond(has_returns, _switch()),
            rx.cond(is_long & ~returns_only, rx.button(
                rx.icon("chevron-down", size=14), "Go to the current step",
                variant="ghost", color="var(--codee-text)", size="1",
                custom_attrs={"onClick": _script("goToCurrentStep")})),
            class_name="th-path-title"),
        rx.cond(returns_only, rx.el.ol(
            rx.foreach(returns, lambda line, index: _return(
                line, index, open_run)), class_name="th-returns"),
            _full_path(open_run)),
        class_name="th-card")


def _full_path(open_run: Any) -> rx.Component:
    earlier, rows = TaskHistoryState.earlier_rows, TaskHistoryState.rows
    return rx.fragment(
        rx.cond(earlier > 0, rx.button(
            "Show ", earlier, rx.cond(earlier == 1, " earlier row",
                                      " earlier rows"),
            variant="soft", width="100%", margin_bottom="0.75rem",
            on_click=TaskHistoryState.show_earlier_rows)),
        rx.el.div(
            rx.el.div(
                rx.el.div(rx.foreach(TaskHistoryState.columns, _column_name),
                          class_name="th-columns"),
                aria_hidden="true", class_name="th-columns-box"),
            rx.el.div(
                rx.el.ol(rx.foreach(rows, lambda row: _path_row(row, open_run)),
                         class_name="th-rows"),
                custom_attrs={"onScroll": _script("moveColumnNames")},
                class_name="th-rows-box"),
            style={"--columns": TaskHistoryState.columns.length()},
            class_name="th-path"),
        _legend())


def _subtask_row(subtask: Var[PathSubtask]) -> rx.Component:
    return rx.link(
        rx.el.span(subtask.key, class_name="th-key"),
        rx.el.span(subtask.title, class_name="th-subtask-title"),
        rx.el.span(rx.badge(subtask.status, color_scheme=subtask.color)),
        rx.cond(subtask.returns != "",
                rx.el.span(subtask.returns, class_name="th-many"),
                rx.el.span("No returns", class_name="th-note")),
        rx.el.span(_time(subtask.updated), class_name="th-note"),
        rx.icon("arrow-right", size=15),
        href=subtask.url, key=subtask.key, class_name="th-subtask")


def _subtasks() -> rx.Component:
    return rx.el.section(
        rx.el.h2("Subtasks"),
        rx.el.div(rx.foreach(TaskHistoryState.subtasks, _subtask_row),
                  class_name="th-subtasks"),
        class_name="th-card")


def _old_check() -> rx.Component:
    """The executor cannot read the tasks provider, so moves are missing."""
    return rx.callout.root(
        rx.callout.icon(rx.icon("triangle-alert", size=16)),
        rx.callout.text(
            rx.el.b(f"Codee could not read {TaskHistoryState.provider} after "
                    f"{_time(TaskHistoryState.checked_at)}."),
            " Newer moves are missing here. Codee tries again each minute."),
        color_scheme="amber", size="1", margin_bottom="1.25rem")


def _not_saved() -> rx.Component:
    return rx.fragment(
        rx.el.h1(TaskHistoryState.key, class_name="th-only-key"),
        rx.el.section(
            rx.spinner(size="3"),
            rx.el.div(rx.el.b("The path is not saved yet"), rx.el.div(
                "Codee saves it in the background. It appears here by itself.",
                class_name="th-note")),
            role="status", class_name="th-card th-saving"),
        rx.el.div(rx.el.i(), rx.el.i(), rx.el.i(), rx.el.i(),
                  aria_hidden="true", class_name="th-skeleton"))


def _no_history() -> rx.Component:
    key = TaskHistoryState.key
    return rx.fragment(
        rx.cond(key != "", rx.el.h1(key, class_name="th-only-key")),
        rx.el.section(
            rx.icon("search-x", size=28),
            rx.el.h2("No history", rx.cond(key != "", f" for {key}", "")),
            rx.cond(
                TaskHistoryState.found == "not_in_provider",
                rx.el.p(f"{TaskHistoryState.provider} does not have this task, "
                        "and Codee has no saved copy of its path."),
                rx.fragment(
                    rx.cond(key != "", rx.el.p(
                        "Codee did not work on this task, or the history is "
                        f"older than {TaskHistoryState.history_days} days and "
                        "Codee deleted it.")),
                    rx.el.p("Check the task key, or find the task in the list "
                            "of runs."))),
            rx.link(rx.icon("search", size=15), "Find it in Runs",
                    href=f"/runs?search={_encoded(key)}", class_name="th-find"),
            class_name="th-card th-empty"))


def _back() -> rx.Component:
    # Only the browser knows the page before, so it is shown after hydration.
    # The key makes Reflex ask again when a different task opens.
    page = _script("pageBefore").call(TaskHistoryState.key).to(dict[str, str])
    return rx.link(rx.icon("arrow-left", size=15), page["name"],
                   href=page["href"], class_name="th-back",
                   custom_attrs={"onClick": _script("goBack")})


def history_button(key: Var[str], **props: Any) -> rx.Component:
    """Opens the history of a task from a different page. No key, no button."""
    return rx.cond(key != "", rx.button(
        ReactRouterLink.create(
            rx.icon("route", size=14), "Task history",
            to=f"{TASK_HISTORY_ROUTE}?key={_encoded(key)}",
            aria_label=f"Task history of {key}"),
        as_child=True, size="1", **props))


def open_task_form() -> rx.Component:
    """The field for the key of a task that is not on the screen."""
    return rx.form(
        rx.flex(
            rx.el.label("Path of one task", html_for="open-task-key",
                        style={"fontSize": "0.85rem", "whiteSpace": "nowrap"}),
            rx.input(id="open-task-key", name="key", placeholder="DEMO-128",
                     required=True, width="8.5rem",
                     custom_attrs={"autoComplete": "off", "spellCheck": False}),
            rx.button(rx.icon("route", size=15), "Open", type="submit",
                      variant="outline"),
            align="center", wrap="wrap", gap="0.5rem"),
        on_submit=TaskHistoryState.open_task, width="auto")


class _Page(Div):
    def add_imports(self) -> dict[str, str]:
        return {"": STYLES.importable_path}


def task_history_view(open_run: Any) -> rx.Component:
    """``open_run`` is the event that shows the run with this id."""
    is_check_old = ((TaskHistoryState.checked_at != "")
                    & (TaskHistoryState.check_age == ""))
    return _Page.create(
        rx.cond(
            TaskHistoryState.is_hydrated & TaskHistoryState.is_read,
            rx.fragment(_back(), rx.match(
                TaskHistoryState.found,
                ("path", rx.fragment(
                    _page_head(), rx.cond(is_check_old, _old_check()),
                    _numbers_row(), _path(open_run),
                    rx.cond(TaskHistoryState.subtasks.length() > 0,
                            _subtasks()))),
                ("not_saved", _not_saved()),
                _no_history()))),
        class_name="th-page")
