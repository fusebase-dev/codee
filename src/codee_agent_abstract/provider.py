import re
import shutil
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from codee_main_context.context import Settings


def resolve_command(command: list[str]) -> list[str]:
    """``command`` with its executable looked up on PATH the way a shell would.

    On Windows an npm-installed CLI is a ``.cmd`` shim (``opencode.cmd``), and
    Popen only tries ``.exe`` on a bare name, so it can't start a CLI that
    ``is_installed`` finds. A name that isn't on PATH is left as it is, so the
    spawn still fails with ``FileNotFoundError``.

    Only for commands whose arguments are fixed: a ``.cmd`` runs under cmd.exe,
    which reinterprets ``&``, ``%`` and newlines in free text such as a prompt.
    """
    path = shutil.which(command[0])
    return [path, *command[1:]] if path else command


def skill_file_prompt(path: Path, cwd: Path, argument: str = "",
                      argument_name: str = "") -> str:
    """``skill_prompt`` of the agents that have no slash command for a skill.

    Names the file as the CLI sees it from ``cwd``, or in full if it's outside.
    """
    if path.is_relative_to(cwd):
        path = path.relative_to(cwd)
    prompt = f"Read {path} and follow its instructions exactly."
    if argument:
        prompt += f" {argument_name or 'ARGUMENT'} = {argument}"
    return prompt


@dataclass(frozen=True)
class AgentModel:
    """One model a coding agent can run, as the admin UI shows and stores it.

    ``id`` is what goes into the skill's ``model:`` frontmatter and onto the CLI;
    ``name`` is the human-readable label ("Claude Opus 5" for ``claude-opus-5``).

    ``efforts`` are the reasoning effort levels the model accepts, in the order
    the agent lists them, and empty for a model with no effort control — the
    skill editor only offers an effort picker when there is something to pick.
    ``default_effort`` is the level the agent uses when none is given, empty
    when the agent doesn't say.

    ``effort_label`` is set when the model's levels are something other than a
    reasoning effort, and names them for the picker (Copilot's Auto offers
    routing tiers). Such a setting always has a value, so the picker has no
    "model default" entry and shows ``default_effort`` until one is chosen.

    ``context_tiers`` are the context windows the model can run with, as
    ``(value, label)`` pairs such as ``("long_context", "1M")``, the first one
    being the default. Empty when the agent offers no choice of window.
    """

    id: str
    name: str
    efforts: tuple[str, ...] = ()
    default_effort: str = ""
    effort_label: str = ""
    context_tiers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PeepEntry:
    """One recent step of a running session, as the dashboard's Peep shows it.

    ``kind`` is ``thinking`` (the model's reasoning, as far as the agent writes
    it down), ``text`` (what the model said) or ``tool`` (a tool it called,
    with ``text`` naming the tool and what it was called on). ``timestamp`` is
    the ISO time the agent logged it, empty when it logged none.
    """

    kind: str
    text: str
    timestamp: str = ""


@dataclass(frozen=True)
class ContextUsage:
    """How full a live session's context window is, as the Peep dialog shows it.

    ``tokens`` is what the model's last call put in the window: its prompt and
    its reply, which the next call carries forward. ``window`` is the size of
    that window. Either is 0 when the agent didn't write it down.
    ``compactions`` is how many times the session has been compacted so far.
    """

    tokens: int = 0
    window: int = 0
    compactions: int = 0


class AgentResponse(str):
    """Agent text with optional diagnostic output for the run record."""

    debug_logs: str

    def __new__(cls, response: str, debug_logs: str = "") -> "AgentResponse":
        value = super().__new__(cls, response)
        value.debug_logs = debug_logs
        return value


class AbstractCodingAgent(ABC):
    """Base class every coding agent (e.g. Claude Code) inherits from.

    A coding agent is constructed from the app ``Settings`` and the working
    directory it should run in, and knows how to run one prompt under a session
    id the caller hands it. The executor never has to know which agent it's
    driving or what configuration that agent needs.
    """

    # How the agent shows up to a human choosing one, and the executable that
    # has to be on PATH for it to run at all. Both are answered by the class
    # rather than by the caller, so the setup wizard can list and detect the
    # agents without knowing anything about them.
    DISPLAY_NAME = ""
    CLI_COMMAND = ""

    # Models to run on when no skill names one, best first. Skill-triggered runs
    # take their model from frontmatter, but internal prompts (workflow
    # inference, setup checks) have none to read. Workflow inference moves down
    # the list when the CLI says a model isn't available. An empty id means
    # whatever the CLI defaults to.
    BEST_MODELS: tuple[str, ...] = ("",)
    # What this CLI's error says when it can't run the model it was given.
    MODEL_UNAVAILABLE: re.Pattern[str] | None = None
    # Whether ``run`` and ``continue_conversation`` take a ``system_note``: a
    # text for the agent that is not a part of the user's message.
    TAKES_SYSTEM_NOTE = False

    def __init__(self, settings: Settings, cwd: Path):
        self._cwd = cwd

    @classmethod
    def is_installed(cls) -> bool:
        """Whether this agent's CLI can be found on PATH.

        Only says the executable exists — not that it is signed in, or that the
        account behind it has credit. That is deliberate: the cheap check is the
        one worth making before anything is configured, and the expensive
        answer comes from the first real run.
        """
        return bool(cls.CLI_COMMAND) and shutil.which(cls.CLI_COMMAND) is not None

    @abstractmethod
    def run(self, user_message: str, session_id: str, model: str = "",
            on_session_id: Callable[[str], None] | None = None,
            effort: str = "", context_tier: str = "") -> str:
        """Run the agent with the message in ``session_id`` and return its text.

        ``model`` is the skill's ``model:`` frontmatter, or empty for the agent's
        default. Agents that read the frontmatter themselves may ignore it.
        ``effort`` is the skill's ``effort:`` frontmatter, a level from the
        model's ``AgentModel.efforts``, or empty for the model's default.
        ``context_tier`` is its ``x-codee-context-tier:``, a value from the
        model's ``AgentModel.context_tiers``, or empty for the default window;
        agents that offer no tiers ignore it.

        ``on_session_id`` is called with the session the agent actually ran
        under, as early as that is known. Most agents are handed one and run
        under it, so they answer immediately; Codex mints its own and answers
        once its CLI says which. The dashboard links a running agent's session
        to a viewer with it, so an agent that reported nothing would be linked
        by an id its CLI never saw.

        Must raise on any failure so callers can retry (SQS keeps the message,
        cron doesn't mark the slot done, email keeps the ``.eml``).
        """
        ...

    def continue_conversation(
        self,
        user_message: str,
        session_id: str,
        model: str = "",
        on_session_id: Callable[[str], None] | None = None,
        effort: str = "",
        context_tier: str = "",
    ) -> str:
        """Continue an existing agent conversation and return its final reply.

        Agents whose normal run command resumes when given an existing session
        need no special implementation. Agents with a distinct resume command
        override this method.
        """
        return self.run(user_message, session_id, model, on_session_id, effort,
                        context_tier)

    def skill_prompt(self, slug: str, path: Path, argument: str = "",
                     argument_name: str = "") -> str:
        """The message that makes this agent run the skill stored at ``path``.

        The default is the slash command Claude Code resolves out of
        ``.claude/skills``. Agents that don't read those skills — every
        issue-triggered one carries ``disable-model-invocation: true``, so they
        won't find it on their own either — override this and name the file.

        ``argument`` is the single value the trigger passes (a task id) and
        ``argument_name`` is what the skill's ``argument-hint`` calls it, empty
        when it names none.
        """
        return f"/{slug} {argument}".strip()

    @classmethod
    def best_models(cls) -> tuple[str, ...]:
        """``BEST_MODELS``: what to run on, best first, for callers with no skill."""
        return cls.BEST_MODELS

    @classmethod
    def best_model(cls) -> str:
        """The first of ``best_models``, for callers that don't fall back."""
        return cls.best_models()[0]

    @classmethod
    def is_model_unavailable(cls, error: Exception) -> bool:
        """Whether ``run`` failed because the CLI can't run the model it was given.

        True means another model may work. Any other failure (a timeout, a
        refused sign-in, a spent budget) would fail the next model too.
        """
        return bool(cls.MODEL_UNAVAILABLE
                    and cls.MODEL_UNAVAILABLE.search(str(error)))

    @classmethod
    def list_models(cls) -> list[AgentModel]:
        """Models this agent offers, best-effort, for the admin UI's picker.

        Returns an empty list when the agent can't be asked. Callers must still
        accept a model id typed by hand, since the list is a convenience rather
        than an allowlist.
        """
        return []

    @classmethod
    def default_model(cls, cwd: Path) -> str:
        """The default model, for an agent whose sessions keep their last one.

        Such an agent continues with the last model when no model is named.
        Empty when the agent goes back to its default by itself, or when its
        default is not known.
        """
        return ""

    @classmethod
    def has_session(cls, session_id: str, cwd: Path) -> bool:
        """Whether the agent can continue ``session_id``, read like ``peep``.

        False before the CLI has saved the first message, after it has deleted
        the session, and for an id that is not one. Never raises.
        """
        return False

    @classmethod
    def peep(cls, session_id: str, cwd: Path,
             limit: int = 10) -> list[PeepEntry] | None:
        """The last ``limit`` steps of a live session, oldest first.

        Read from the transcript the agent's CLI writes as it goes, because
        the run itself belongs to the executor, another process. ``cwd`` is
        the directory the agent was started in, which some CLIs file their
        transcripts under.

        None means this agent keeps no transcript Codee can read. An empty
        list means it does but nothing is there yet, which is also the answer
        before the CLI has written its first line. Never raises.
        """
        return None

    @classmethod
    def context_usage(cls, session_id: str,
                      cwd: Path) -> ContextUsage | None:
        """How full a live session's context window is, read like ``peep``.

        None when this agent keeps no transcript Codee can read, or the
        transcript says nothing about it yet. Never raises.
        """
        return None

    @classmethod
    def run_cost(cls, session_id: str, cwd: Path, since: str) -> float | None:
        """The API price in USD of the tokens the session used from ``since``.

        ``since`` is an ISO time: a continued session has earlier runs in the
        same transcript. None when this agent keeps no transcript Codee can
        read, or a model in it has no known price. Never raises.
        """
        return None

    def describe(self) -> str:
        """Human-readable one-liner about this agent, for logs."""
        return type(self).__name__
