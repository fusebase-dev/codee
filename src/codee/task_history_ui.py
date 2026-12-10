"""The page Task history of the admin UI: the path of one task.

It shows only what the executor saved in ``codee.db``, see ``lib.task_history``.
It sends no request to the tasks provider.
"""
import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import reflex as rx
from pydantic import BaseModel
from reflex.components.el import Div
from reflex_base.utils.imports import ImportVar
from reflex_base.vars import VarData
from reflex_base.vars.base import Var
from reflex_base.vars.function import FunctionStringVar

from codee.admin_service import AdminService
from codee.lib import task_history
from codee.lib.task_history import SavedPath
from codee.lib.task_path import Row, Step, TaskPath, Workflow, build_path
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
# A step with more runs shows their number.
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
    # What is before and after the time in the details: "Moved here by Anna on"
    # and ". Stayed 2 h."
    before: str
    after: str


class PathLine(BaseModel):
    """A return or a Blocked period, between two rows."""

    # Empty if the row has no line.
    id: str = ""
    title: str = ""
    author: str = ""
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


class TaskHistoryState(rx.State):
    # The task that the values below are for.
    key: str = ""
    is_saved: bool = False
    provider: str = ""
    url: str = ""
    # When the executor last looked for changes, empty if it never did.
    checked_at: str = ""
    # "1 min ago", empty if the check is old.
    check_age: str = ""
    head: TaskHead = TaskHead()
    numbers: TaskNumbers = TaskNumbers()
    columns: list[PathColumn] = []
    rows: list[PathRow] = []
    # How many rows are not shown. It does not change while the page is open,
    # so that a new row does not hide the one that the user reads.
    earlier_rows: int = 0
    # The id of the step or line with open details.
    open: str = ""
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
            is_same = self.is_read and self.is_saved
            if not is_same:
                self.open = ""
            reader = _Reader(key, self.earlier_rows if is_same else None)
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
    def toggle(self, entry_id: str) -> None:
        self.open = "" if self.open == entry_id else entry_id

    @rx.event
    def show_earlier_rows(self) -> Any:
        self.earlier_rows = 0
        return TaskHistoryState.follow


class _Reader:
    """Reads one task, and builds its path only if something changed."""

    def __init__(self, key: str, earlier_rows: int | None) -> None:
        self._key = key
        self._earlier_rows = earlier_rows
        self._workflow: Workflow | None = None
        self._saved: SavedPath | None = None
        self._built_at = datetime.min.replace(tzinfo=timezone.utc)

    def read(self, now: datetime) -> dict[str, Any]:
        """The values of ``TaskHistoryState`` that can be different now."""
        view = {"key": self._key}
        saved = task_history.read_path(_service.context, self._key)
        # An empty row: the tasks provider does not have the task.
        if saved is None or not saved.task.updated:
            return view | {"is_saved": False}
        view |= {"is_saved": True, **_check(now)}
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


def _path_view(saved: SavedPath, path: TaskPath,
               earlier_rows: int) -> dict[str, Any]:
    # From the file: the settings of _service do not change when the user
    # saves the Settings page.
    settings = _service.load_settings()
    task_url = _service.task_url()
    places = {column.status.casefold(): place
              for place, column in enumerate(path.columns)}
    rows = [_row(row, path, places) for row in path.rows[earlier_rows:]]
    if earlier_rows:
        rows[0].line = PathLine()  # it starts in a row that is not shown
    return {
        "provider": TASKS_PROVIDERS[settings.tasks_provider].DISPLAY_NAME,
        "url": task_url(saved.task.key),
        "head": _head(saved, path, task_url),
        "numbers": _numbers(path),
        "columns": [PathColumn(
            status=column.status, time=_duration(column.seconds),
            visits=f"{column.visits} times" if column.visits > 1 else "")
            for column in path.columns],
        "rows": rows,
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
        failed=f"{path.failed_runs:,} failed" if path.failed_runs else "")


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
        id=f"line-{step.position}", title=title, author=step.author,
        at=step.at, reason=step.reason.text, is_blocked=step.is_blocked,
        is_current=step.is_blocked and step.left is None,
        from_column=from_column, to_column=to_column, before=before, after=after)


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


def _count(number: int, one: str) -> str:
    return f"{number:,} {one}{'' if number == 1 else 's'}"


def history_url(key: str) -> str:
    return f"{TASK_HISTORY_ROUTE}?key={quote(key, safe='')}"


def _script(name: str) -> FunctionStringVar:
    """A function of codee_task_history.js."""
    return FunctionStringVar.create(name, _var_data=VarData(
        imports={SCRIPT.importable_path: [ImportVar(tag=name)]}))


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
        class_name="th-numbers")


def _details(title: Var | str, entry: Var, *content: Any,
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
                           on_click=TaskHistoryState.toggle(entry.id))),
        *content,
        aria_label=title, class_name=f"th-details {class_name}")


def _step_box(step: Var[PathStep]) -> rx.Component:
    label = (
        f"{step.status}, {_time(step.at)}, {step.author}"
        f"{rx.cond(step.runs != '', f', {step.runs}', '')}"
        f"{rx.cond(step.failed != '', f', {step.failed}', '')}"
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


def _line_box(row: Var[PathRow]) -> rx.Component:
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
        rx.cond(TaskHistoryState.open == line.id, _details(
            rx.cond(line.is_blocked, "Why it was blocked",
                    "Why it was returned"),
            line, rx.el.p(line.reason), class_name="is-line")),
        rx.cond(row.steps.length() > 0, rx.el.i(class_name="th-tip")),
        style={"--from": line.from_column, "--to": line.to_column},
        class_name=f"th-line-row {rx.cond(line.is_blocked, 'is-blocked', '')} "
                   f"{rx.cond(row.steps.length() > 0, '', 'is-last')}")


def _path_row(row: Var[PathRow]) -> rx.Component:
    return rx.fragment(
        rx.cond(row.line.id != "", _line_box(row)),
        rx.cond(row.steps.length() > 0, rx.el.li(
            rx.el.ol(rx.foreach(row.steps, _step_box), class_name="th-steps"))),
        rx.foreach(row.steps, lambda step: rx.cond(
            TaskHistoryState.open == step.id,
            rx.el.li(_details(step.status, step), key=step.id))),
        key=row.id)


def _column_name(column: Var[PathColumn]) -> rx.Component:
    return rx.el.div(
        rx.el.b(column.status),
        rx.el.span(rx.cond(column.visits != "", rx.el.span(column.visits)),
                   rx.el.span(column.time)),
        key=column.status, class_name="th-column")


def _legend() -> rx.Component:
    return rx.el.div(
        rx.el.span(rx.el.i(class_name="by-codee"), "moved by Codee"),
        rx.el.span(rx.el.i(class_name="by-person"), "moved by a person"),
        rx.el.span(rx.el.i(class_name="is-return"), "returned"),
        rx.el.span(rx.el.i(class_name="is-human"), "waited for a person"),
        rx.el.span("Click a step or a return to read the details."),
        class_name="th-legend")


def _path() -> rx.Component:
    earlier, rows = TaskHistoryState.earlier_rows, TaskHistoryState.rows
    return rx.el.section(
        rx.el.div(
            rx.el.h2("Path"),
            rx.cond(earlier + rows.length() > ROWS_ON_SCREEN, rx.button(
                rx.icon("chevron-down", size=14), "Go to the current step",
                variant="ghost", color="var(--codee-text)", size="1",
                custom_attrs={"onClick": _script("goToCurrentStep")})),
            class_name="th-path-title"),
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
                rx.el.ol(rx.foreach(rows, _path_row), class_name="th-rows"),
                custom_attrs={"onScroll": _script("moveColumnNames")},
                class_name="th-rows-box"),
            style={"--columns": TaskHistoryState.columns.length()},
            class_name="th-path"),
        _legend(),
        class_name="th-card")


def _no_history() -> rx.Component:
    return rx.el.section(
        rx.icon("search-x", size=28),
        rx.el.h1("No history", rx.cond(
            TaskHistoryState.key != "", f" for {TaskHistoryState.key}", "")),
        class_name="th-card th-empty")


class _Page(Div):
    def add_imports(self) -> dict[str, str]:
        return {"": STYLES.importable_path}


def task_history_view() -> rx.Component:
    return _Page.create(
        rx.link(rx.icon("arrow-left", size=15), "Dashboard", href="/",
                class_name="th-back"),
        rx.cond(TaskHistoryState.is_hydrated & TaskHistoryState.is_read, rx.cond(
            TaskHistoryState.is_saved,
            rx.fragment(_page_head(), _numbers_row(), _path()),
            _no_history())),
        class_name="th-page")
