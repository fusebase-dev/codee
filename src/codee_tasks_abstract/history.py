"""The history of one task, in the same form for every tasks provider.

Every time here is ISO 8601 in UTC (``+00:00``), so text order is time order.
``is_codee`` is ``None`` when the provider cannot know it: in Azure DevOps the
agent can use the account of a person.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TaskMove:
    """The task came into ``to_status``. The first move is its creation."""

    at: str
    to_status: str
    author: str
    is_codee: bool | None


@dataclass(frozen=True)
class TaskComment:
    id: str
    at: str
    author: str
    is_codee: bool | None
    # The start of the comment as plain text, for one line on the page.
    summary: str
    # The full comment as markdown.
    body: str


@dataclass(frozen=True)
class TaskHistory:
    """One task or subtask with all its moves and comments, oldest first."""

    key: str
    parent_key: str
    parent_title: str
    title: str
    type: str
    status: str
    # The last change in the provider. A different value means: read it again.
    updated: str
    moves: list[TaskMove] = field(default_factory=list)
    comments: list[TaskComment] = field(default_factory=list)


@dataclass(frozen=True)
class ChangedTask:
    """A task that changed in the provider, before its history is read."""

    key: str
    parent_key: str
    updated: str
