"""The path of one task through the workflow, made from its saved history.

Saved data in, rows for the page Task history out: no request, no database and
no user interface. The rules:

- The columns have the order of the workflow. A status that the workflow does
  not know goes right after the status from which the task first entered it.
- A return is a move to the left. To enter or leave Blocked is not a return.
- A row goes only to the right. A return or a Blocked period starts a new row.
"""
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, NamedTuple

from codee_tasks_abstract.comment_html import SUMMARY_LENGTH
from codee_tasks_abstract.history import TaskComment, TaskHistory, TaskMove
from codee_voice.speech import plain_text

from codee.lib.task_history import SavedPath, TaskRun

CODEE = "Codee"
# A comment that the mover writes so shortly before or after a move explains it.
_WITH_MOVE = timedelta(minutes=5)
# The work ends here in each workflow. A graph often has only one of them, and
# without this a cancelled task waits for a person for ever.
_FINAL = {"done", "closed", "completed", "cancelled", "canceled", "removed"}


@dataclass(frozen=True)
class Workflow:
    """The statuses of one work item. Upper and lower case do not matter."""

    order: tuple[str, ...] = ()
    # A skill starts in these statuses.
    triggers: frozenset[str] = frozenset()
    # The work ends in these statuses, and in those of ``_FINAL``.
    final: frozenset[str] = frozenset()
    # A skill only passes through these statuses, so no person must act there.
    automatic: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Reason:
    """Why the task was returned or blocked."""

    kind: Literal["comment", "answer", "subtasks", "none"]
    # One line of plain text. The page reads the full text with the id.
    text: str
    comment_id: str = ""
    run_id: int | None = None


@dataclass(frozen=True)
class SubtaskChange:
    """A subtask was added or returned."""

    at: str
    key: str
    title: str
    # "Added by Anna" or "Returned to In progress".
    what: str


@dataclass
class Step:
    """One stay of the task in a status."""

    # The place in ``TaskPath.steps``.
    position: int
    status: str
    at: str
    # ``None`` for the current step.
    left: str | None
    seconds: float
    # Who moved the task here. "Codee" if ``by_codee``.
    author: str
    by_codee: bool
    is_return: bool
    is_blocked: bool
    # Most of the time no agent worked, and no skill starts in this status or
    # only passes through it.
    waits: bool
    # The current step, and an agent works now.
    live: bool = False
    # The comment that came with the move into this status, written before it.
    arrival: TaskComment | None = None
    # The comments, runs and changed subtasks of this step, oldest first.
    comments: list[TaskComment] = field(default_factory=list)
    runs: list[TaskRun] = field(default_factory=list)
    subtasks: list[SubtaskChange] = field(default_factory=list)
    # Only for a return and for Blocked: why the task came here.
    reason: Reason | None = None
    # The price of the runs that started in this step. A run that goes on
    # into the next steps counts only here.
    cost_usd: float = 0.0

    @property
    def failed_runs(self) -> int:
        return _failed(self.runs)


@dataclass(frozen=True)
class Row:
    # The return or the Blocked period that starts the row, ``None`` for the
    # first row. A return is also the first of ``steps``, Blocked is not.
    start: Step | None
    steps: list[Step]


@dataclass(frozen=True)
class Column:
    status: str
    visits: int
    seconds: float
    cost_usd: float


@dataclass(frozen=True)
class Subtask:
    key: str
    title: str
    status: str
    returns: int
    updated: str
    is_done: bool
    # As ``Step.waits``, for its current status.
    waits: bool


@dataclass(frozen=True)
class TaskPath:
    steps: list[Step]
    rows: list[Row]
    columns: list[Column]
    returns: list[Step]
    # From which status the task was returned and how often, as the columns.
    returned_from: list[tuple[str, int]]
    # The task is in a final status, so its time does not grow.
    is_done: bool
    seconds: float
    waited_seconds: float
    # All runs of the path, with the one in progress.
    runs: list[TaskRun]
    work_seconds: float
    failed_runs: int
    # The price of all runs with a known price, and how many finished runs
    # have no price: older runs, or an agent with no transcript.
    cost_usd: float
    unpriced_runs: int
    subtasks: list[Subtask]


class _Span(NamedTuple):
    start: datetime
    end: datetime


def build_path(saved: SavedPath, workflow: Workflow, now: datetime) -> TaskPath:
    """The path of a task that has moves: its first move is its creation."""
    task = saved.task
    # Jira can have a move into the same status.
    moves = [move for position, move in enumerate(task.moves)
             if position == 0 or move.to_status.casefold()
             != task.moves[position - 1].to_status.casefold()]
    times = [_time(move.at) for move in moves]
    final = _FINAL | _folded(workflow.final)
    no_wait = (final | _folded(workflow.triggers)
               | _folded(workflow.automatic))
    is_done = moves[-1].to_status.casefold() in final
    end = times[-1] if is_done else max(now, times[-1])

    # Codee works on a subtask in the runs of its parent. The runs before the
    # subtask was added and after it was done belong to other subtasks.
    parent_runs = [run for run in saved.parent_runs
                   if _time(run.started_at) < end
                   and _run_end(run, now) > times[0]]
    runs = sorted([*saved.runs, *parent_runs], key=lambda run: run.started_at)
    spans = [_Span(_time(run.started_at), _run_end(run, now)) for run in runs]
    work = _joined(spans)

    order = _merged_order(workflow.order, moves)
    returns = _return_positions(order, moves)
    steps = []
    for position, move in enumerate(moves):
        is_last = position == len(moves) - 1
        stay = _Span(times[position],
                     max(now, times[-1]) if is_last else times[position + 1])
        seconds = _seconds(stay)
        is_blocked = _is_blocked(move.to_status)
        by_codee = _by_codee(move, times[position], work)
        steps.append(Step(
            position=position, status=move.to_status, at=move.at,
            left=None if is_last else moves[position + 1].at, seconds=seconds,
            author=CODEE if by_codee else move.author, by_codee=by_codee,
            is_return=position in returns, is_blocked=is_blocked,
            waits=_waits(move.to_status, stay, no_wait, work)))

    comments = []
    for comment in task.comments:
        at = _time(comment.at)
        if _by_codee(comment, at, work):
            comment = replace(comment, author=CODEE, is_codee=True)
        comments.append((at, comment))
        _step_at(steps, times, at).comments.append(comment)
    for run, span in zip(runs, spans):
        # From the step in which the run started to the one in which it ended.
        first = _step_at(steps, times, span.start).position
        steps[first].cost_usd += run.cost_usd or 0
        for step in steps[first:max(first + 1, bisect_left(times, span.end))]:
            step.runs.append(run)
    for change in _subtask_changes(saved.subtasks, workflow.order, work):
        at = _time(change.at)
        if at >= times[0]:
            _step_at(steps, times, at).subtasks.append(change)

    last = steps[-1]
    # An agent of the parent can work on another subtask, while this one waits.
    last.live = _in_progress(saved.runs) or (
        _in_progress(parent_runs) and not last.waits and not last.is_blocked)
    _explain(steps, times, comments)

    returned = [step for step in steps if step.is_return]
    columns = _columns(order, steps)
    returned_from = Counter(steps[step.position - 1].status.casefold()
                            for step in returned)
    return TaskPath(
        steps=steps, rows=_rows(steps), columns=columns, returns=returned,
        returned_from=[(column.status, returned_from[column.status.casefold()])
                       for column in columns
                       if returned_from[column.status.casefold()]],
        is_done=is_done, seconds=_seconds(_Span(times[0], end)),
        waited_seconds=sum(step.seconds for step in steps if step.waits),
        runs=runs, work_seconds=sum(map(_seconds, spans)),
        failed_runs=_failed(runs),
        cost_usd=sum(run.cost_usd or 0 for run in runs),
        unpriced_runs=sum(run.cost_usd is None and run.ended_at is not None
                          for run in runs),
        subtasks=[Subtask(
            subtask.key, subtask.title, subtask.status,
            len(_returns(subtask, workflow.order)), subtask.updated,
            is_done=subtask.status.casefold() in final,
            waits=_waits(subtask.status, _Span(_time(subtask.moves[-1].at), now),
                         no_wait, work)) for subtask in saved.subtasks])


def _is_blocked(status: str) -> bool:
    return status.casefold() == "blocked"


def _waits(status: str, stay: _Span, no_wait: set[str],
           work: list[_Span]) -> bool:
    return (not _is_blocked(status) and status.casefold() not in no_wait
            and _overlap(work, stay) < _seconds(stay) / 2)


def _merged_order(order: Iterable[str], moves: list[TaskMove]) -> list[str]:
    """The order of the columns, with the statuses that the workflow lacks.

    Blocked has no column.
    """
    merged = [status.casefold() for status in order if not _is_blocked(status)]
    previous = None
    for move in moves:
        status = move.to_status.casefold()
        if _is_blocked(status):
            continue
        if status not in merged:
            place = 0 if previous is None else merged.index(previous) + 1
            merged.insert(place, status)
        previous = status
    return merged


def _return_positions(order: list[str], moves: list[TaskMove]) -> set[int]:
    places = {status: place for place, status in enumerate(order)}
    # Blocked has no place, so it is never a part of a return.
    visited = [places.get(move.to_status.casefold()) for move in moves]
    return {position for position in range(1, len(moves))
            if visited[position] is not None
            and visited[position - 1] is not None
            and visited[position] < visited[position - 1]}


def _returns(task: TaskHistory, order: Iterable[str]) -> list[TaskMove]:
    positions = _return_positions(_merged_order(order, task.moves), task.moves)
    return [task.moves[position] for position in sorted(positions)]


def _rows(steps: list[Step]) -> list[Row]:
    rows: list[Row] = []
    for step in steps:
        if step.is_blocked:
            rows.append(Row(step, []))
        elif step.is_return:
            rows.append(Row(step, [step]))
        elif not rows:
            rows.append(Row(None, [step]))
        else:
            rows[-1].steps.append(step)
    return rows


def _columns(order: list[str], steps: list[Step]) -> list[Column]:
    columns = []
    for status in order:
        visits = [step for step in steps if step.status.casefold() == status]
        if visits:
            columns.append(Column(visits[-1].status, len(visits),
                                  sum(step.seconds for step in visits),
                                  sum(step.cost_usd for step in visits)))
    return columns


def _subtask_changes(subtasks: list[TaskHistory], order: Iterable[str],
                     work: list[_Span]) -> list[SubtaskChange]:
    """The subtasks that were added or returned, oldest change first."""
    changes = []
    for subtask in subtasks:
        added = subtask.moves[0]
        by_codee = _by_codee(added, _time(added.at), work)
        changes.append(SubtaskChange(
            added.at, subtask.key, subtask.title,
            f"Added by {CODEE if by_codee else added.author}"))
        for move in _returns(subtask, order):
            changes.append(SubtaskChange(move.at, subtask.key, subtask.title,
                                         f"Returned to {move.to_status}"))
    return sorted(changes, key=lambda change: change.at)


def _explain(steps: list[Step], times: list[datetime],
             comments: list[tuple[datetime, TaskComment]]) -> None:
    """Add to each step the comment and the reason of the move into it."""
    used: set[str] = set()
    for step, moved_at in zip(steps, times):
        before = [comment for _, comment in _between(
                      comments, moved_at - _WITH_MOVE, moved_at)
                  if comment.author == step.author]
        step.arrival = before[-1] if before else None
        if step.is_return or step.is_blocked:
            step.reason = _reason(steps, times, comments, step, used)
            used.add(step.reason.comment_id)


def _reason(steps: list[Step], times: list[datetime],
            comments: list[tuple[datetime, TaskComment]], step: Step,
            used: set[str]) -> Reason:
    """Why the task came into ``step``, from what happened before the move."""
    moved_at = times[step.position]
    previous = steps[step.position - 1] if step.position else step
    until = moved_at + _WITH_MOVE
    following = steps[step.position + 1:step.position + 2]
    if following and following[0].author == step.author:
        # What the mover writes after the next own move explains that move.
        until = min(until, times[following[0].position])
    candidates = [(at, comment) for at, comment in _between(
        comments, times[previous.position], until) if comment.id not in used]
    own = [comment for _, comment in candidates
           if comment.author == step.author]
    # Not what came with the move into the previous status, shortly after it.
    others = [comment for at, comment in candidates
              if at < moved_at and comment.author != step.author
              and (comment.author != previous.author
                   or at >= times[previous.position] + _WITH_MOVE)]
    if own or others:
        comment = (own or others)[-1]
        return Reason("comment", comment.summary, comment_id=comment.id)
    if step.by_codee:
        for run in reversed(previous.runs):
            is_active = _time(run.started_at) <= moved_at and (
                run.ended_at is None or _time(run.ended_at) >= moved_at)
            if is_active and run.answer:
                return Reason("answer", _one_line(plain_text(run.answer)),
                              run_id=run.id)
    if previous.subtasks:
        changes = ", ".join(f"{change.key} {change.title}: "
                            f"{change.what[0].lower()}{change.what[1:]}"
                            for change in previous.subtasks)
        return Reason("subtasks", _one_line(f"No comment. {changes}."))
    return Reason("none", "No comment was written for this "
                          f"{'return' if step.is_return else 'step'}.")


def _one_line(text: str) -> str:
    return " ".join(text.split())[:SUMMARY_LENGTH]


def _by_codee(entry: TaskMove | TaskComment, at: datetime,
              work: list[_Span]) -> bool:
    """Whether Codee did it. The runs decide if the provider does not know."""
    if entry.is_codee is not None:
        return entry.is_codee
    place = bisect_right(work, at, key=lambda span: span.start)
    return place > 0 and at <= work[place - 1].end


def _step_at(steps: list[Step], times: list[datetime], at: datetime) -> Step:
    """The step at this moment, the first one for a time before the creation."""
    return steps[max(bisect_right(times, at) - 1, 0)]


def _between(comments: list[tuple[datetime, TaskComment]], start: datetime,
             end: datetime) -> list[tuple[datetime, TaskComment]]:
    """The comments from ``start`` to before ``end``."""
    return comments[bisect_left(comments, start, key=lambda entry: entry[0]):
                    bisect_left(comments, end, key=lambda entry: entry[0])]


def _joined(spans: list[_Span]) -> list[_Span]:
    """The times in which at least one run was active. ``spans`` is sorted."""
    joined: list[_Span] = []
    for span in spans:
        if joined and span.start <= joined[-1].end:
            joined[-1] = _Span(joined[-1].start, max(joined[-1].end, span.end))
        else:
            joined.append(span)
    return joined


def _overlap(work: list[_Span], stay: _Span) -> float:
    """How many seconds of ``stay`` at least one run was active."""
    first = max(bisect_right(work, stay.start, key=lambda span: span.start) - 1, 0)
    after = bisect_left(work, stay.end, key=lambda span: span.start)
    return sum(_seconds(_Span(max(span.start, stay.start),
                              min(span.end, stay.end)))
               for span in work[first:after])


def _seconds(span: _Span) -> float:
    return max(0.0, (span.end - span.start).total_seconds())


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _run_end(run: TaskRun, now: datetime) -> datetime:
    return _time(run.ended_at) if run.ended_at else now


def _in_progress(runs: list[TaskRun]) -> bool:
    return any(run.ended_at is None for run in runs)


def _failed(runs: list[TaskRun]) -> int:
    return sum(run.status == "failed" for run in runs)


def _folded(statuses: Iterable[str]) -> set[str]:
    return {status.casefold() for status in statuses}
