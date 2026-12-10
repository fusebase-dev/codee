from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from itertools import zip_longest

from codee_main_context.context import Settings
from codee_tasks_abstract.history import ChangedTask, TaskHistory


class TasksProviderError(Exception):
    """The provider could not reach its backend, or was refused by it.

    Carries a message meant for a human: the settings page shows it verbatim
    when a connection check fails, so it should say what went wrong (bad token,
    unknown project, unreachable host) rather than name an internal call.
    """


@dataclass
class Task:
    """Provider-agnostic representation of a task to be worked on.

    Models the fields the executor reads out of a JIRA issue, so any provider
    (JIRA, Azure DevOps, ...) can be reduced to the same shape.
    """

    key: str
    summary: str
    status: str
    issue_type: str
    priority: str
    labels: list[str] = field(default_factory=list)
    parent: "Task | None" = None
    # What the backend itself calls this item's type ("User Story", "Bug"), as
    # opposed to ``issue_type``, which carries the Codee work item it was
    # polled as. Both are kept because the mapping between them is lossy in
    # both directions: a type Codee was never pointed at passes through
    # unmapped and may collide with a Codee name by accident, and a work item
    # found by a query of the user's own is named by that query rather than by
    # any type at all.
    work_item_type: str = ""
    # Every backend type this installation pointed a Codee work item at,
    # case-folded. Empty for a provider with no such mapping, which is what
    # leaves ``is_parent_codee_work_item`` answering "no" for it.
    codee_work_item_types: frozenset[str] = frozenset()

    @property
    def is_parent_codee_work_item(self) -> bool:
        """Whether this item hangs under one Codee polls in its own right.

        A parent of a mapped type gets its own agent run, and that run is what
        decides what its children need — so the child is left alone here
        rather than worked a second time beside it. Whatever state the parent
        rests in, and whether or not the poll itself returned it, the answer is
        the same one its type gives.

        Only types answer it. A work item the user selects with a query of
        their own (JQL, WIQL) names no type, and nothing in a parent says
        whether that condition would have claimed it — so such a work item
        shields nothing, and its children are polled on their own terms.
        """
        parent = self.parent
        if parent is None or not parent.work_item_type:
            return False
        return parent.work_item_type.casefold() in self.codee_work_item_types


def merge_work_item_tasks(results: list[list["Task"]]) -> list["Task"]:
    """One list of tasks out of one query's worth of them per work item.

    Every Codee work item is polled with its own query, because only the query
    that found an item says which work item it is — a condition written by the
    user cannot be re-run against a result to ask "was this one yours?". What
    comes back is one already-ordered list per work item, and nothing in it
    orders them against each other: the backend ranked each query's own
    results, but a "High" in one backlog is not comparable to a "High" in
    another, and no answer the backend gave says whose first item should be
    worked first.

    So they are interleaved rather than concatenated: one from each in turn.
    That keeps every query's own order, and gives every work item a share of
    the agents the executor has free — concatenating would let one long backlog
    hold up every other work item for as long as it stayed full.

    An item two queries both matched is kept once, under the first work item
    that claimed it, which is the same first-wins rule the type mapping uses.
    """
    merged: list["Task"] = []
    seen: set[str] = set()
    for round_ in zip_longest(*results):
        for task in round_:
            if task is not None and task.key not in seen:
                seen.add(task.key)
                merged.append(task)
    return merged


@dataclass(frozen=True)
class McpServer:
    """A stdio MCP server that lets a coding agent talk to a provider's backend.

    Described in the shape every MCP client agrees on — a command, its arguments
    and the environment it needs — and nothing more. Which config file this ends
    up in, and under which key, differs per coding agent; that translation is the
    caller's business, so a provider only has to know its own server.

    ``requires`` is the one thing the config file can't express: what has to be
    present on the machine for that command to start at all — a toolchain, a
    signed-in CLI. Writing the config is not the same as being able to run it,
    and the user is the only one who can close that gap.
    """

    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    requires: str = ""


class AbstractTasksProvider(ABC):
    """Base class every tasks provider (e.g. JIRA) inherits from.

    A provider is constructed from the app ``Settings`` and initializes itself
    from its own stored credentials, so the executor never has to know which
    provider it's talking to or what configuration that provider needs.
    """

    # How the provider shows up to a human choosing one ("Azure DevOps" rather
    # than ``azure_devops``). On the class for the same reason MCP_SERVER_NAME
    # is: the setup wizard can name a provider it has not configured yet.
    DISPLAY_NAME = ""

    # Key ``mcp_server`` writes its server under, empty for a provider that has
    # none. A constant on the class rather than a field on the server, so a
    # provider missing its credentials can still be asked whether the server it
    # would describe is already installed.
    MCP_SERVER_NAME = ""

    def __init__(self, settings: Settings):
        """Initialize the provider from the stored settings."""

    @abstractmethod
    def is_configured(self) -> bool:
        """Whether the provider has enough configuration to fetch tasks."""
        ...

    @abstractmethod
    def get_tasks(self, statuses: list[str],
                  raise_errors: bool = False) -> list[Task]:
        """Return agent-owned tasks in the requested statuses, highest priority first.

        ``raise_errors`` says who is asking. The polling executor leaves it off:
        a tick has to survive a rotated token or an outage, so a failure is
        logged and reported as "nothing to do" and the next tick tries again.
        The settings check turns it on, because there the failure is the answer,
        and it gets a ``TasksProviderError`` carrying what the backend said.
        """
        ...

    def list_work_item_types(self) -> list[str]:
        """Every work item type name the backend offers, for the settings page.

        Which of them Codee actually polls is the user's choice, made by
        pointing each Codee work item at one of these; the provider only has to
        say what there is to choose from. Asked with the credentials sitting on
        the settings form, so it has to answer before anything is saved.

        Raises ``TasksProviderError`` when the backend can't be reached or
        refuses — the settings page shows that message beside the empty list.
        An empty list means the provider has no way to enumerate them, which
        leaves the user typing the name the backend uses.
        """
        return []

    def work_item_types_scope(self) -> str:
        """Where ``list_work_item_types`` looks, in the user's own vocabulary.

        The settings page prints this beside the count, because a list that is
        narrower than the backend as a whole is indistinguishable from a broken
        one otherwise: a project defining five types and a failed fetch that
        fell back to five mapped names look identical in a dropdown.
        """
        return ""

    def verify_connection(self, statuses: list[str]) -> tuple[bool, str]:
        """Pull tasks for real and report the outcome, for the settings page."""
        try:
            tasks = self.get_tasks(statuses, raise_errors=True)
        except TasksProviderError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 - the UI must never see a traceback
            return False, f"{type(exc).__name__}: {exc}"
        return True, self._verified_message(tasks)

    def _verified_message(self, tasks: list[Task]) -> str:
        """Say what came back, naming a few tasks so the user recognizes them.

        The statuses queried are left out: there is one per issue-triggered
        skill, and the list is long enough to bury the answer the user came for.
        """
        if not tasks:
            return (f"Connected to {self.describe()}. "
                    "No tasks are waiting for it right now.")
        preview = ", ".join(f"{task.key} {task.summary}" for task in tasks[:3])
        more = f", +{len(tasks) - 3} more" if len(tasks) > 3 else ""
        return (f"Connected to {self.describe()}. "
                f"Pulled {len(tasks)} task(s): {preview}{more}")

    def task_url(self, key: str) -> str:
        """Where a human opens this task in the backend's own UI.

        Empty when the provider cannot address it — no configuration to build a
        link out of, or a key that is not one of its own. A caller that shows
        the key prints it as plain text then, rather than linking nowhere.
        """
        return ""

    def changed_tasks(self, since: str) -> list[ChangedTask]:
        """Tasks that changed after this time, also by a comment.

        ``since`` is ISO 8601 with a time zone. The list can have more tasks
        than that, but never less. Raises ``TasksProviderError`` when the
        backend gives no answer. An empty list is also the answer of a provider
        that cannot tell.
        """
        return []

    def read_history(self, key: str, saved: dict[str, str],
                     ) -> tuple[list[str], list[TaskHistory]]:
        """The task and its subtasks: all keys, and the history of changed ones.

        ``saved`` has the ``updated`` value of each saved copy, by key. A task
        that still has this value is in the keys, but its history is not read.

        Both lists are empty when the backend does not have the task. Raises
        ``TasksProviderError`` when the backend gives no answer.
        """
        return [], []

    def mcp_server(self) -> McpServer | None:
        """The MCP server a coding agent needs to reach this provider's backend.

        Lets the agent working a task read and update it at the source instead of
        being handed a summary of it. ``None`` means there is nothing to offer:
        either the provider has no such server, or the stored credentials don't
        describe one yet.
        """
        return None

    def mcp_check_steps(self, summary: str) -> list[str] | None:
        """Ordered instructions that prove an agent can drive this backend.

        Written in the provider's own vocabulary — its project, its statuses —
        and ending with the item that was created closed again, so a check
        leaves nothing open behind it. ``summary`` is the title the caller wants
        that item to carry, which is how it stays recognizable afterwards.

        ``None`` when the provider can't describe such a round trip. How the
        steps reach an agent, and what it must answer with, is the caller's
        business — the same split as ``mcp_server``.
        """
        return None

    def describe(self) -> str:
        """Human-readable one-liner about this provider's config, for logs."""
        return type(self).__name__
