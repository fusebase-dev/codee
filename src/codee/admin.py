"""Reflex UI for managing Codee."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import reflex as rx
from pydantic import BaseModel

from codee.admin_api import api_app
from codee.sign_in import (
    OWN_USER_HEADER, PAGE_SCRIPT, SIGN_OUT_PATH, SignInGate)
from codee.admin_service import (
    AGENTS_FILE, TASKS_CHECKS, WORKFLOW_HIGHLIGHT_GROUPS, AdminService,
    SKILL_TYPES, WorkflowGeneration, context_tier_label, normalize_work_items)
from codee.chat_ui import CHAT_ROUTE, ChatState, chat_view, dashboard_chat
from codee.integrations_ui import (
    INTEGRATIONS_ROUTE, IntegrationsState, integrations_view)
from codee.lib.web_access import is_own_origin
from codee.model_select import ModelOption, model_select
from codee.task_history_ui import (
    TASK_HISTORY_ROUTE, TaskHistoryState, history_button, open_task_form,
    runs_url, task_history_view)
from codee.workflow_graph import workflow_graph
from codee_main_context.context import (
    DEFAULT_ISSUE_TYPES, HISTORY_DAYS_MAX, SettingsError, TasksProvider,
    credential_field)
from codee_plugin_abstract.plugin import (
    FieldOption, format_field_options, parse_field_options)

SERVICE = AdminService()

RUNS_PAGE_SIZE = 20
# How many of the latest runs the dashboard lists before pointing at /runs.
DASHBOARD_RUNS = 9
# The agents a skill can be run by, as the editor's picker lists them. Built
# once: which agents exist is decided by this build, not by the settings.
DEFAULT_AGENT_OPTION = "Default agent"
# How many of a running session's last steps the Peep dialog shows.
PEEP_STEPS = 10
# The effort picker's value for "no effort set": a select item can't be empty.
EFFORT_DEFAULT = "__default__"
AGENT_NAMES = {agent["code"]: agent["name"] for agent in SERVICE.list_agents()}
AGENT_CODES = {name: code for code, name in AGENT_NAMES.items()}
AGENT_OPTIONS = [DEFAULT_AGENT_OPTION, *AGENT_NAMES.values()]
# How often the workflow page picks up the lines the generation reported.
WORKFLOW_PROGRESS_INTERVAL = 0.5
# How often the dashboard asks for the accounts' allowances. The service caches
# the answer for longer still; this only decides how soon a fresh cache is
# picked up, and how long a reading can be older than the cache allows before
# the page catches up. Allowance moves over hours, so neither number needs to
# be small — and a dashboard left open all day is the thing that turns a small
# one into a rate limit on Anthropic's side.
USAGE_POLL_INTERVAL = 60
# Whether this machine has the Claude Code CLI, and so whether the settings
# page offers its access keys at all. Asked once: an agent does not get
# installed or uninstalled under a running Codee, and the answer shapes the
# page rather than anything the user can change on it.
CLAUDE_CODE_AVAILABLE = SERVICE.claude_code_available()
CODEX_AVAILABLE = SERVICE.codex_available()
GITHUB_COPILOT_AVAILABLE = SERVICE.github_copilot_available()
# What each plugin trigger explains about itself, by skill type. Plugins are
# read once per process, so this is fixed for the life of the admin.
TRIGGER_DESCRIPTIONS = SERVICE.trigger_descriptions()


def _skill_summary(skill: dict[str, str]) -> SkillSummary:
    """One listing row, with its agent named the way the editor's picker does."""
    return SkillSummary(**{
        **skill,
        "agent": AGENT_NAMES.get(skill["agent"], DEFAULT_AGENT_OPTION),
        "context_tier": context_tier_label(skill["context_tier"])})


def _model_option(models: list["ModelOption"],
                  model_id: str) -> "ModelOption | None":
    """The catalog entry for ``model_id``, or None when the catalog lacks it."""
    for model in models:
        if model.id == model_id:
            return model
    return None


def _effort_options(model: "ModelOption | None", effort: str) -> list[str]:
    """The levels ``model`` takes, plus ``effort`` when the model lacks it."""
    options = list(model.efforts) if model else []
    if effort and effort not in options:
        options.append(effort)
    return options


def _run_record(run: dict[str, Any], query: str) -> "RunRecord":
    """One run as the run cards draw it, its text marked for ``query``."""
    message = (run.get("message") or "").strip()
    user_message = (run.get("user_message") or message).strip()
    response = (run.get("response") or "").strip()
    preview = _run_preview(message, user_message,
                           response, query)
    key, url = run.get("task_key") or "", run.get("task_url") or ""
    linked = bool(key and url) and preview.rstrip().endswith(key)
    return RunRecord(
        skill_name=run["skill_name"],
        trigger_type=run["trigger_type"],
        status=run["status"],
        error=run.get("error") or "",
        started_at=run["started_at"],
        ended_at=run["ended_at"],
        duration_label=run["duration_label"],
        relative_age_label=run["relative_age_label"],
        session_id=run.get("session_id") or "",
        message=message,
        user_message=user_message,
        response=response,
        debug_logs=run.get("debug_logs") or "",
        preview=preview,
        viewer_url=(SERVICE.session_viewer.format(session_id=run["session_id"])
                    if SERVICE.session_viewer and run.get("session_id") else ""),
        task_key=key,
        task_url=url,
        preview_prefix=preview.rstrip()[:-len(key)] if linked else preview,
        preview_task_url=url if linked else "",
        history_key=key if run["trigger_type"] == "issue" else "",
        preview_parts=_highlight_parts(preview, query),
        message_parts=_highlight_parts(message, query),
        user_message_parts=_highlight_parts(
            user_message, query),
        response_parts=_highlight_parts(response, query),
    )


def _usage_row(account: Any) -> "ClaudeAccount":
    """One account's dashboard row, with its percentages rounded to whole numbers.

    Rounded here rather than in the service because it is a presentation
    choice: the meter takes an integer, and nobody reads an allowance to a
    decimal place. A window that was never read keeps its -1.
    """
    return ClaudeAccount(**{
        **account.__dict__,
        "session_percent": _percent(account.session_percent),
        "weekly_percent": _percent(account.weekly_percent)})


def _percent(value: float) -> int:
    return -1 if value < 0 else round(value)


def local_datetime(value: rx.Var) -> rx.Component:
    """Render an ISO timestamp in the browser's locale and timezone."""
    return rx.moment(
        date=value,
        local=True,
        locale=rx.Var(_js_expr="navigator.language"),
        format="L LT",
    )


def _save_toast(persisted: bool, pushed: bool, message: str) -> Any:
    """Warn instead of erroring when the change landed on disk but not in Git."""
    if not persisted:
        return rx.toast.error(message)
    return rx.toast.success(message) if pushed else rx.toast.warning(message)


class SkillSummary(BaseModel):
    slug: str
    name: str
    description: str
    type: str
    # The agent as the card names it, so always filled in: a skill that names
    # none is run by the default one, which is worth saying on the card.
    agent: str = ""
    model: str = ""
    effort: str = ""
    # The skill's `x-codee-context-tier:` as a person reads it, empty for the
    # model's default window.
    context_tier: str = ""
    issue_status: str = ""
    issue_type: str = ""
    # The plugin that installed the skill, empty for one of the project's own.
    plugin: str = ""
    # Why it clashes with another issue skill, empty when it doesn't.
    conflict: str = ""


class FieldOptionModel(BaseModel):
    """One option of a searchable plugin field: stored value, shown label."""
    value: str
    label: str


class PluginSkillField(BaseModel):
    """One field a plugin trigger asks for in the skill editor."""
    skill_type: str
    key: str
    label: str
    hint: str = ""
    placeholder: str = ""
    multiline: bool = False
    searchable: bool = False
    # Typed in as badges; ``tag_values`` are the badges, ``value`` their lines.
    tags: bool = False
    tag_values: list[str] = []
    choices: list[FieldOptionModel] = []
    # Shown only while the field ``visible_when_key`` holds this value.
    visible_when_key: str = ""
    visible_when_value: str = ""
    value: str = ""
    # A searchable field's picks, which ``value`` is written from.
    selected: list[FieldOptionModel] = []


def _shown(fields: list, item: Any) -> bool:
    """Whether a field's ``visible_when`` holds among ``fields``."""
    if not item.visible_when_key:
        return True
    return any(other.key == item.visible_when_key
               and other.value == item.visible_when_value for other in fields)


def _with_visibility(section: "PluginSection") -> "PluginSection":
    return section.model_copy(update={"fields": [
        item.model_copy(update={"visible": _shown(section.fields, item)})
        for item in section.fields]})


def _with_tags(item: PluginSkillField, tags: list[str]) -> PluginSkillField:
    """A badges field holding ``tags``, stored one per line."""
    return item.model_copy(update={"tag_values": tags,
                                   "value": "\n".join(tags)})


def _with_selected(item: PluginSkillField,
                   selected: list[FieldOptionModel]) -> PluginSkillField:
    """A searchable field holding ``selected``, its stored lines to match."""
    return item.model_copy(update={
        "selected": selected,
        "value": format_field_options(
            [FieldOption(option.value, option.label) for option in selected])})


class PluginSettingField(BaseModel):
    key: str
    label: str
    hint: str = ""
    placeholder: str = ""
    secret: bool = False
    multiline: bool = False
    choices: list[FieldOptionModel] = []
    visible_when_key: str = ""
    visible_when_value: str = ""
    # Whether its visible_when condition holds right now.
    visible: bool = True
    value: str = ""


class PluginLogEntry(BaseModel):
    time: str
    status: str
    title: str
    detail: str = ""


# The reason tells what to correct. 4 seconds, the default, are too short for it.
SIGN_IN_ERROR_MS = 15_000


class PluginSection(BaseModel):
    """One installed plugin on the Plugins page."""
    name: str
    label: str
    package: str = ""
    version: str = ""
    enabled: bool = True
    # Buttons the plugin puts on its card: value is the action's key.
    actions: list[FieldOptionModel] = []
    # The label of the card's log button, empty for a plugin without a log.
    log_label: str = ""
    # The card's download button, empty for a plugin without one.
    download_label: str = ""
    download_url: str = ""
    description: str = ""
    supports_sign_in: bool = False
    # The plugin signs people in to Codee: see SIGNS_IN_USERS.
    signs_in_users: bool = False
    signed_in_as: str = ""
    redirect_uri: str = ""
    triggers: str = ""
    skills: str = ""
    fields: list[PluginSettingField] = []


class ConversationMessage(BaseModel):
    role: str
    content: str


class ClaudeAccount(BaseModel):
    """One connected Claude account as the settings page lists it.

    No token in sight: the page needs to say which account this is and whether
    it is the one in use, and nothing more. A credential that never leaves the
    server cannot leak from the browser.
    """

    id: int
    # The email the sign-in was granted by. Only empty for an account whose
    # profile could not be read when it was connected.
    label: str
    subscription: str = ""
    # The one the executor is running Claude Code on right now, per SQLite.
    # It just answers "which of these is live?", which is the first thing
    # anyone looking at this list wants to know.
    in_use: bool = False
    # The account's refresh token has run out, so nothing can renew it and
    # rotation skips it. The only thing on this row the user has to act on.
    needs_reconnect: bool = False
    # Percent of each window already spent, and when each comes back. Whole
    # numbers, because that is what the meter takes and what anyone reads off
    # it. -1 means the usage was never read, which has to draw differently
    # from zero.
    session_percent: int = -1
    weekly_percent: int = -1
    session_resets: str = ""
    weekly_resets: str = ""
    usage_error: str = ""


class MemoryEntry(BaseModel):
    title: str
    file: str
    hook: str
    lineno: int
    raw: str
    matched: bool


class RepositorySummary(BaseModel):
    name: str
    url: str
    default_branch: str


class ActiveJob(BaseModel):
    id: int = 0
    message: str
    elapsed_label: str
    viewer_url: str
    # The prompt up to the work item it names, so the row can print that part
    # as a link; the whole prompt when there is nothing to link.
    prompt_prefix: str = ""
    # The work item an issue-triggered run was started for, and where the tasks
    # provider shows it. Both empty unless the provider can address it.
    task_key: str = ""
    task_url: str = ""
    # The task whose history has this run, also if the provider has no link.
    history_key: str = ""
    # Who is doing the work: the coding agent's display name, and the model the
    # triggering skill asked for. ``model`` is empty when the skill named none,
    # which the row reads as the agent running on its own default.
    agent: str = ""
    model: str = ""


class PeepStep(BaseModel):
    """One recent step of a running session in the Peep dialog.

    ``kind`` is ``thinking``, ``text`` or ``tool``; ``timestamp`` is ISO, empty
    when the agent logged none.
    """

    kind: str
    text: str
    timestamp: str = ""


def _context_summary(context: dict[str, int] | None) -> str:
    """One line on how full a session's context window is, "" when unknown.

    Reads "Context: 41,245 / 128,000 tokens (32%) · 1 compaction", dropping
    the window and share when the agent didn't say how big it is.
    """
    if not context:
        return ""
    tokens, window = context["tokens"], context["window"]
    compactions = context["compactions"]
    parts = []
    if tokens and window:
        parts.append(f"{tokens:,} / {window:,} tokens ({tokens / window:.0%})")
    elif tokens:
        parts.append(f"{tokens:,} tokens")
    parts.append(f"{compactions} compaction{'' if compactions == 1 else 's'}")
    return "Context: " + " · ".join(parts)


def _active_job(job: dict[str, Any]) -> ActiveJob:
    """One in-flight run as its dashboard row reads it.

    The prompt is split around the work item the run was triggered for, so the
    row can print that part as a link into the tasks provider and still read as
    the single line the agent was handed. Only a work item the provider can
    address is split off — and only while the truncated prompt still ends with
    it, so a long prompt cut mid-key stays plain text rather than linking to
    half a key.
    """
    message = (job.get("message") or "(no prompt)")[:140]
    key = job.get("task_key") or ""
    url = job.get("task_url") or ""
    linked = bool(url) and message.rstrip().endswith(key)
    return ActiveJob(
        id=job["id"],
        message=message,
        prompt_prefix=message.rstrip()[:-len(key)] if linked else message,
        task_key=key if linked else "",
        task_url=url if linked else "",
        history_key=job.get("history_key") or "",
        elapsed_label=job["elapsed_label"],
        viewer_url=(SERVICE.session_viewer.format(session_id=job["session_id"])
                    if SERVICE.session_viewer and job.get("session_id") else ""),
        agent=job.get("agent") or "",
        model=job.get("model") or "",
    )


class CheckResult(BaseModel):
    """One line of the tasks-provider check list on the settings page.

    ``status`` is where it is rather than how it went: a check has to be on
    screen before it has an answer, so "waiting" and "running" are states of the
    same row that later becomes ``ok`` or ``failed``.
    """

    name: str
    status: str
    message: str = ""


def pending_checks(done: list[CheckResult]) -> list[CheckResult]:
    """The finished checks, then the running one, then the ones still to come."""
    rows = list(done)
    for position, name in enumerate(TASKS_CHECKS[len(done):], start=len(done)):
        rows.append(CheckResult(
            name=name,
            status="running" if position == len(done) else "waiting"))
    return rows


def check_result(check: dict[str, Any]) -> CheckResult:
    return CheckResult(name=check["name"],
                       status="ok" if check["ok"] else "failed",
                       message=check["message"])


class WorkItem(BaseModel):
    """One row of the work item mapping on the settings page.

    A row says how its work item is found, in one of two ways. In ``types``
    mode it names the backend's own work item types — a list, because one Codee
    work item can stand for several of them at once: a Codee `task` that is
    both a "Task" and a "Bug" over there is still one work item, handled by one
    set of skills. In ``query`` mode it carries a condition in the provider's
    own language, which replaces the type list entirely.

    Both are kept while the page is open, so switching between the modes does
    not throw away what the other one held. Only the active one is saved —
    a stored query is what says the row is in query mode, so a row switched
    back to types has to give its query up.

    ``fixed`` marks the work items Codee cannot run without: they are listed
    like the rest and pointed at whatever the backend calls them, but their
    name is not the user's to change and they have no remove button.
    """

    name: str
    provider_types: list[str] = []
    query: str = ""
    mode: str = "types"
    fixed: bool = False


class WorkflowSection(BaseModel):
    """One Codee work item's status graph, as the workflow page renders it."""

    issue_type: str
    title: str
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    warnings: list[str] = []


class RunTextPart(BaseModel):
    text: str
    matched: bool = False


def _highlight_parts(text: str, query: str) -> list[RunTextPart]:
    """Split plain text into safely rendered, case-insensitive search matches."""
    query = query.strip()
    if not text or not query:
        return []
    parts = []
    position = 0
    for match in re.finditer(re.escape(query), text, re.IGNORECASE):
        if match.start() > position:
            parts.append(RunTextPart(text=text[position:match.start()]))
        parts.append(RunTextPart(text=match.group(), matched=True))
        position = match.end()
    if not parts:
        return []
    if position < len(text):
        parts.append(RunTextPart(text=text[position:]))
    return parts


def _run_preview(message: str, user_message: str, response: str,
                 query: str) -> str:
    """Show the first hit in the row, including hits buried in responses."""
    query = query.strip()
    if query:
        for label, text in (("", message), ("Prompt: ", user_message),
                            ("LLM response: ", response)):
            match = re.search(re.escape(query), text, re.IGNORECASE)
            if match:
                start = max(0, match.start() - 30)
                end = max(start + 120 - len(label), match.end())
                excerpt = text[start:end].replace("\n", " ")
                return (label + ("..." if start else "") + excerpt
                        + ("..." if end < len(text) else ""))
    first_line = message.splitlines()[0] if message else "No message"
    return first_line[:120] + ("..." if len(first_line) > 120 else "")


class RunRecord(BaseModel):
    skill_name: str
    trigger_type: str
    status: str
    error: str
    started_at: str
    ended_at: str
    duration_label: str
    relative_age_label: str
    session_id: str
    message: str
    user_message: str
    response: str
    debug_logs: str
    preview: str
    viewer_url: str
    task_key: str = ""
    task_url: str = ""
    # The preview split around the work item it ends with, so the tile can
    # link that key in place. ``preview_task_url`` is empty when it can't.
    preview_prefix: str = ""
    preview_task_url: str = ""
    # The task whose history has this run, empty for a chat, a cron job etc.
    history_key: str = ""
    preview_parts: list[RunTextPart] = []
    message_parts: list[RunTextPart] = []
    user_message_parts: list[RunTextPart] = []
    response_parts: list[RunTextPart] = []


EMPTY_RUN = RunRecord(**{name: "" for name, field in
                         RunRecord.model_fields.items() if field.is_required()})


def _tab_closed(state: rx.State) -> bool:
    """The tab of this state is closed. A background loop must end then: a
    closed tab does not open another page, so the other checks never stop it.
    After a cut connection, Reflex connects again and runs on_load."""
    return (state.router.session.client_token
            not in app.event_namespace.token_to_sid)


class AdminState(rx.State):
    skills: list[SkillSummary] = []
    skill_query: str = ""
    skill_filter: str = "All"
    new_skill_name: str = ""
    selected_skill: str = ""
    skill_name: str = ""
    skill_description: str = ""
    skill_model: str = ""
    # The skill's `effort:`, empty for the model's own default.
    skill_effort: str = ""
    # The skill's `x-codee-context-tier:`, empty for the default window.
    skill_context_tier: str = ""
    # The agent code the skill declares, empty for the default agent.
    skill_agent: str = ""
    skill_type: str = "knowledge"
    skill_cron: str = "0 0 * * *"
    skill_email: str = ""
    skill_sqs: str = ""
    skill_issue_status: str = ""
    skill_issue_type: str = "story"
    skill_body: str = ""
    skill_extra: str = ""
    skill_extra_enabled: bool = False
    # The plugin that installed the open skill; set, the editor is read-only.
    skill_plugin: str = ""
    skill_conflict: str = ""
    # The plugin triggers' per-skill fields with the open skill's values.
    skill_plugin_fields: list[PluginSkillField] = []
    # How many skills clash as issue triggers, for the sidebar's Skills link.
    skill_conflict_count: int = 0
    # The search under a searchable plugin field: which field it is for,
    # what was typed, and what the plugin found.
    field_search_key: str = ""
    field_search_query: str = ""
    field_search_results: list[FieldOptionModel] = []
    field_search_error: str = ""
    field_searching: bool = False
    # What is being typed into a badges field, and which field that is.
    tag_draft_key: str = ""
    tag_draft: str = ""

    plugin_sections: list[PluginSection] = []
    plugin_errors: list[str] = []
    # The card action running ("<plugin>:<action>"), and the last result,
    # shown on the card of the plugin it ran for.
    plugin_action_running: str = ""
    plugin_action_plugin: str = ""
    plugin_action_ok: bool = False
    plugin_action_message: str = ""
    # The log dialog: whose log, under what title, and what it holds.
    plugin_log_open: bool = False
    plugin_log_name: str = ""
    plugin_log_title: str = ""
    plugin_log_entries: list[PluginLogEntry] = []
    plugin_log_loading: bool = False
    plugin_log_error: str = ""
    # The question before a plugin that signs users in is turned off.
    turn_off_open: bool = False
    turn_off_name: str = ""
    turn_off_label: str = ""
    turn_off_address: str = ""

    agent_models: list[ModelOption] = []
    model_query: str = ""
    models_loading: bool = False

    editing_agents: bool = False
    agents_content: str = ""

    memories: list[MemoryEntry] = []
    selected_memory: str = ""
    memory_content: str = ""

    repositories: list[RepositorySummary] = []
    new_repository_url: str = ""
    adding_repository: bool = False

    active_jobs: list[ActiveJob] = []
    # The session the kill confirmation is asking about. Held here rather than
    # read off the row that opened it: the list redraws every second, and a
    # row index can belong to another session by the time "Kill" is pressed.
    kill_job_id: int = 0
    kill_job_label: str = ""
    # The session the Peep dialog shows, held for the same reason, with the
    # last steps read from its transcript. ``peep_note`` says why there are
    # none, or that the session has finished since. ``peep_context`` is one
    # line on how full its context window is, empty when the agent can't tell.
    peep_job_id: int = 0
    peep_job_label: str = ""
    peep_steps: list[PeepStep] = []
    peep_note: str = ""
    peep_context: str = ""
    paused: bool = False
    total_runs: int = 0
    last_24h_runs: int = 0
    hourly_runs: list[dict[str, Any]] = []
    dashboard_runs: list[RunRecord] = []
    # A copy of the run whose details are open, so the dashboard's
    # once-a-second refresh cannot swap another run in under the reader.
    run_detail: RunRecord = EMPTY_RUN
    run_detail_open: bool = False
    # Which visit is polling the dashboard. Every visit takes the poll over
    # from the one before it, so a poll no visit is watching any more cannot
    # leave the page frozen on the numbers it last wrote.
    dashboard_watch: int = 0

    # The accounts with their allowance, for the dashboard widget. Separate
    # from ``claude_code_accounts``, which the settings page fills without a
    # network call: this one costs a request per account and is refreshed on a
    # slow loop of its own.
    claude_account_usage: list[ClaudeAccount] = []
    claude_usage_loading: bool = False
    # The account a "Set current" click is switching to, or 0. One at a time:
    # two switches racing would leave the CLI on whichever wrote last.
    claude_switching_account: int = 0
    # The same three for the Codex (ChatGPT) accounts.
    codex_account_usage: list[ClaudeAccount] = []
    codex_usage_loading: bool = False
    codex_switching_account: int = 0

    runs: list[RunRecord] = []
    runs_has_more: bool = False
    runs_loading: bool = False
    runs_query: str = ""
    runs_watch: int = 0
    session_viewer: str = SERVICE.session_viewer

    workflow_sections: list[WorkflowSection] = []
    workflow_error: str = ""
    workflow_loading: bool = False
    # Whether a generation is in flight at all. Separate from the spinner that
    # replaces the page, because a run started while a graph is on screen has
    # to show somewhere too: a Regenerate that reports nothing reads as a
    # button that does nothing.
    workflow_running: bool = False
    # What the generation is doing right now, newest line last. Inferring a
    # graph is minutes of coding-agent work, so a bare spinner says too little.
    workflow_progress: list[str] = []
    # Which visit is watching the generation. Every visit takes the watch over
    # from the one before it, so a watcher that can no longer reach this page
    # cannot leave it on a spinner until Codee is restarted.
    workflow_watch: int = 0
    # The model the workflow is generated with, saved per coding agent: the one
    # picked (empty for none) and every one that is tried, in order.
    workflow_agent: str = ""
    workflow_model: str = ""
    workflow_models: list[str] = []
    workflow_model_options: list[ModelOption] = []
    workflow_model_query: str = ""
    workflow_models_loading: bool = False
    edge_menu_skills: list[str] = []
    edge_menu_left: str = "0px"
    edge_menu_top: str = "0px"
    # The hovered transition's evidence quotes, shown next to the pointer so
    # an arrow can explain itself without being clicked.
    edge_tooltip_reasons: list[str] = []
    edge_tooltip_left: str = "0px"
    edge_tooltip_top: str = "0px"

    tasks_provider: str = "jira"
    coding_agent: str = "claude_code"
    github_copilot_prompt_prefix: str = ""
    max_parallel_agents: str = "3"
    history_days: str = "365"
    # The question before a shorter period deletes something, empty if closed.
    history_question: str = ""
    agent_test_open: bool = False
    agent_test_input: str = ""
    agent_test_session_id: str = ""
    agent_test_messages: list[ConversationMessage] = []
    agent_test_sending: bool = False
    agent_test_generation: int = 0
    agent_test_model: str = ""
    agent_test_models: list[ModelOption] = []
    agent_test_model_query: str = ""
    agent_test_models_loading: bool = False
    # Whether the executor runs Claude Code on the connected accounts instead
    # of leaving ~/.claude/.credentials.json alone.
    claude_code_rotate_keys: bool = False
    claude_code_accounts: list[ClaudeAccount] = []
    # The sign-in in flight, if any: the page shows the URL to open and waits
    # for the code. The verifier behind it is backend-only — it is what proves
    # the code was redeemed by whoever asked for it, so it never goes to the
    # browser.
    claude_code_authorize_url: str = ""
    _claude_code_authorization: Any = None
    claude_code_auth_code: str = ""
    claude_code_connecting: bool = False
    # Codex rotation: the switch, the accounts, and a sign-in in flight. The
    # PKCE verifier stays on the backend, like the Claude one.
    codex_rotate_accounts: bool = False
    codex_accounts: list[ClaudeAccount] = []
    codex_authorize_url: str = ""
    _codex_authorization: Any = None
    codex_auth_code: str = ""
    codex_connecting: bool = False
    jira_base_url: str = ""
    jira_account_email: str = ""
    jira_api_token: str = ""
    jira_project: str = ""
    # The extra query clause each provider's poll is narrowed by, kept in a
    # field of its own per provider like the credentials are: it is written in
    # that provider's query language, so switching provider has to swap it.
    jira_task_filter: str = ""
    azure_task_filter: str = ""
    azure_organization_url: str = ""
    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: str = ""
    azure_connected: bool = False
    azure_account: str = ""
    azure_expires_label: str = ""
    azure_redirect_uri: str = ""
    work_items: list[WorkItem] = []
    # Rows edited this session but left behind by a provider switch, keyed by
    # the provider they were edited for. The credentials get this for free by
    # having a flat field per provider; the mapping is one shared list, so it
    # has to be parked by hand or switching away and back would discard it.
    other_work_items: dict[str, list[WorkItem]] = {}
    provider_work_item_types: list[str] = []
    # Where the fetched list came from, in the provider's own words. Shown
    # beside the count, because a list narrower than the backend as a whole
    # otherwise reads as types gone missing.
    provider_work_item_types_scope: str = ""
    work_item_types_loading: bool = False
    work_item_types_error: str = ""
    skill_issue_types: list[str] = list(DEFAULT_ISSUE_TYPES)
    tasks_verifying: bool = False
    tasks_checks: list[CheckResult] = []
    mcp_setup_ok: bool = False
    mcp_setup_message: str = ""
    mcp_configured: bool = False

    @rx.var
    def filtered_skills(self) -> list[SkillSummary]:
        query = self.skill_query.strip().lower()
        return [
            skill for skill in self.skills
            if (not query or query in f"{skill.name} {skill.description}".lower())
            and (self.skill_filter == "All" or skill.type == self.skill_filter)
        ]

    @rx.var
    def active_plugin_fields(self) -> list[PluginSkillField]:
        """The selected plugin trigger's fields that apply right now.

        Empty for any other type; a field whose ``visible_when`` doesn't hold
        (topics while the mode is "all messages") is left out.
        """
        fields = [item for item in self.skill_plugin_fields
                  if item.skill_type == self.skill_type]
        return [item for item in fields if _shown(fields, item)]

    @rx.var
    def active_trigger_description(self) -> str:
        """The selected plugin trigger's description, empty for any other type."""
        return TRIGGER_DESCRIPTIONS.get(self.skill_type, "")

    @rx.var
    def agents_card_visible(self) -> bool:
        """AGENTS.md is not a skill, so only an unfiltered search can hide it."""
        return (self.skill_filter == "All"
                and self.skill_query.strip().lower() in AGENTS_FILE.lower())

    @rx.var
    def cron_description(self) -> str:
        return SERVICE.describe_cron(self.skill_cron)

    @rx.var
    def filtered_models(self) -> list[ModelOption]:
        query = self.model_query.strip().lower()
        return [
            model for model in self.agent_models
            if not query or query in f"{model.name} {model.id}".lower()
        ]

    @rx.var
    def skill_agent_label(self) -> str:
        """The picker's label for the agent the skill declares."""
        return AGENT_NAMES.get(self.skill_agent, DEFAULT_AGENT_OPTION)

    @rx.var
    def skill_agent_hint(self) -> str:
        """What the picked agent means for the skill, under the select."""
        if not self.skill_agent:
            return ("Runs on the default agent from Settings, so changing that "
                    "setting moves this skill too.")
        return (f"Saved as x-codee-agent: {self.skill_agent} in the skill "
                "frontmatter.")

    @rx.var
    def skill_model_label(self) -> str:
        """Friendly name of the selected model, falling back to the raw code."""
        if not self.skill_model:
            return "Agent default"
        for model in self.agent_models:
            if model.id == self.skill_model:
                return model.name
        return self.skill_model

    @rx.var
    def skill_effort_options(self) -> list[str]:
        """The effort levels the picked model takes, for the effort picker.

        Empty — and the picker hidden — for a model with no effort control, and
        for one the catalog doesn't know (the agent's default, a hand-typed id,
        or a catalog that hasn't arrived), since nothing says what it takes. An
        effort the skill already carries is always listed, so a value written by
        hand stays visible and can be cleared rather than being dropped unseen.
        """
        return _effort_options(
            _model_option(self.agent_models, self.skill_model),
            self.skill_effort)

    @rx.var
    def skill_effort_choices(self) -> list[list[str]]:
        """``[value, label]`` for each effort option; a tier reads capitalized."""
        model = _model_option(self.agent_models, self.skill_model)
        tiered = bool(model and model.effort_label)
        return [[option, option.capitalize() if tiered else option]
                for option in _effort_options(model, self.skill_effort)]

    @rx.var
    def skill_effort_label(self) -> str:
        """The picker's title: what the picked model calls its levels."""
        model = _model_option(self.agent_models, self.skill_model)
        return (model.effort_label if model and model.effort_label
                else "Reasoning effort")

    @rx.var
    def skill_effort_has_default(self) -> bool:
        """Whether the picker offers "Model default".

        A tier always has a value, so for a tiered model the picker shows its
        default level selected instead.
        """
        model = _model_option(self.agent_models, self.skill_model)
        return not (model and model.effort_label)

    @rx.var
    def skill_effort_value(self) -> str:
        """The effort picker's value; the select can't hold an empty one."""
        model = _model_option(self.agent_models, self.skill_model)
        if not self.skill_effort and model and model.effort_label:
            return model.default_effort
        return self.skill_effort or EFFORT_DEFAULT

    @rx.var
    def skill_effort_default_label(self) -> str:
        """The "no effort set" choice, naming the model's default when known."""
        model = _model_option(self.agent_models, self.skill_model)
        if model and model.default_effort:
            return f"Model default ({model.default_effort})"
        return "Model default"

    @rx.var
    def skill_effort_unlisted(self) -> bool:
        """Whether the skill's effort is one the picked model doesn't list."""
        model = _model_option(self.agent_models, self.skill_model)
        return bool(self.skill_effort) and (
            model is None or self.skill_effort not in model.efforts)

    @rx.var
    def skill_context_choices(self) -> list[list[str]]:
        """``[value, label]`` for each context window the picked model offers.

        Empty, and the picker hidden, for a model with no choice of window. A
        tier the skill already carries is always listed, as with effort.
        """
        model = _model_option(self.agent_models, self.skill_model)
        choices = [list(tier) for tier in model.context_tiers] if model else []
        if (self.skill_context_tier
                and all(value != self.skill_context_tier
                        for value, _ in choices)):
            choices.append([self.skill_context_tier, self.skill_context_tier])
        return choices

    @rx.var
    def skill_context_value(self) -> str:
        """The context picker's value: the skill's tier, or the default one."""
        model = _model_option(self.agent_models, self.skill_model)
        if self.skill_context_tier or not (model and model.context_tiers):
            return self.skill_context_tier
        return model.context_tiers[0][0]

    @rx.var
    def custom_model_query(self) -> str:
        """The search text when it names no known model, so it can be used as-is."""
        query = self.model_query.strip()
        if not query or any(model.id == query for model in self.agent_models):
            return ""
        return query

    @rx.var
    def filtered_agent_test_models(self) -> list[ModelOption]:
        query = self.agent_test_model_query.strip().lower()
        return [
            model for model in self.agent_test_models
            if not query or query in f"{model.name} {model.id}".lower()
        ]

    @rx.var
    def agent_test_model_label(self) -> str:
        if not self.agent_test_model:
            return "Agent default"
        for model in self.agent_test_models:
            if model.id == self.agent_test_model:
                return model.name
        return self.agent_test_model

    @rx.var
    def custom_agent_test_model_query(self) -> str:
        query = self.agent_test_model_query.strip()
        if not query or any(
            model.id == query for model in self.agent_test_models
        ):
            return ""
        return query

    @rx.var
    def active_route(self) -> str:
        return self.router.url.path.rstrip("/") or "/"

    @rx.var
    def signed_in_user(self) -> str:
        """The email for the sidebar, or "" while no plugin signs users in."""
        return self.router.headers.raw_headers.get(OWN_USER_HEADER.decode(), "")

    def set_skill_query(self, value: str) -> None:
        self.skill_query = value

    def set_skill_filter(self, value: str) -> None:
        self.skill_filter = value

    def set_new_skill_name(self, value: str) -> None:
        self.new_skill_name = value

    def set_skill_name(self, value: str) -> None:
        self.skill_name = value

    def set_skill_description(self, value: str) -> None:
        self.skill_description = value

    def set_skill_type(self, value: str) -> None:
        self.skill_type = value

    def set_skill_agent(self, label: str) -> Any:
        """Pick the agent the skill runs on, and re-fetch its model catalog.

        The model goes back to the agent's default: model ids belong to one
        agent, so the one that was picked names nothing on the new one.
        """
        agent = AGENT_CODES.get(label, "")
        if agent == self.skill_agent:
            return None
        self.skill_agent = agent
        self.skill_model = ""
        self.skill_effort = ""
        self.skill_context_tier = ""
        self.model_query = ""
        return AdminState.load_agent_models

    def set_model_query(self, value: str) -> None:
        self.model_query = value

    def choose_model(self, model_id: str) -> None:
        """Pick a model from the list, or use whatever the user typed.

        An effort or context window the newly picked model is known not to
        take is cleared, since it would only make that model's run fail. One
        the catalog can't vouch either way for stays, and the picker keeps
        showing it.
        """
        self.skill_model = model_id.strip()
        self.model_query = ""
        model = _model_option(self.agent_models, self.skill_model)
        if model is None:
            return
        if self.skill_effort not in model.efforts:
            self.skill_effort = ""
        if all(value != self.skill_context_tier
               for value, _ in model.context_tiers):
            self.skill_context_tier = ""

    def set_skill_effort(self, value: str) -> None:
        self.skill_effort = "" if value == EFFORT_DEFAULT else value

    def set_skill_context_tier(self, value: str) -> None:
        """Pick a context window; the model's default one is stored as unset."""
        model = _model_option(self.agent_models, self.skill_model)
        default = model.context_tiers[0][0] if model and model.context_tiers else ""
        self.skill_context_tier = "" if value == default else value

    @rx.event(background=True)
    async def load_agent_models(self) -> None:
        """Fetch the catalog of the agent this skill runs on, off the event loop.

        Asking an agent can mean spawning its CLI, so this runs in the
        background while the skill list renders; the picker still accepts a
        hand-typed model code if the list never arrives.

        A fetch whose agent has been picked away from while it was in flight
        drops its answer: the newer pick has one of its own coming, and the
        catalogs of two agents share no model ids to confuse.
        """
        async with self:
            agent = self.skill_agent
            self.agent_models = []
            self.models_loading = True
        try:
            models = await asyncio.to_thread(SERVICE.list_agent_models, agent)
        except Exception:
            models = []
        async with self:
            if self.skill_agent != agent:
                return
            self.agent_models = [ModelOption(**model) for model in models]
            self.models_loading = False

    def set_skill_cron(self, value: str) -> None:
        self.skill_cron = value

    def set_skill_email(self, value: str) -> None:
        self.skill_email = value

    def set_skill_sqs(self, value: str) -> None:
        self.skill_sqs = value

    def set_skill_issue_status(self, value: str) -> None:
        self.skill_issue_status = value

    def set_skill_issue_type(self, value: str) -> None:
        self.skill_issue_type = value

    def set_skill_body(self, value: str) -> None:
        self.skill_body = value

    def set_skill_extra(self, value: str) -> None:
        self.skill_extra = value

    def set_skill_extra_enabled(self, value: bool) -> None:
        self.skill_extra_enabled = value

    def set_skill_plugin_field(self, key: str, value: str) -> None:
        self.skill_plugin_fields = [
            item.model_copy(update={"value": value}) if item.key == key
            else item for item in self.skill_plugin_fields]

    def search_field(self, key: str, query: str) -> Any:
        self.field_search_key = key
        self.field_search_query = query
        return AdminState.run_field_search

    def open_field_search(self, key: str, opened: bool) -> Any:
        """Opening a picker lists every option, before anything is typed."""
        if not opened:
            return None
        self.field_search_results = []
        return self.search_field(key, "")

    def refresh_field_search(self, key: str) -> Any:
        """Search again with the plugin's cached options dropped."""
        self.field_search_key = key
        return AdminState.run_field_search(True)

    @rx.event(background=True)
    async def run_field_search(self, refresh: bool = False) -> None:
        """Ask the plugin off the event loop: it may call a remote API.

        An answer for a query that has since been typed over is dropped; the
        newer query has its own on the way.
        """
        async with self:
            key, query = self.field_search_key, self.field_search_query
            self.field_searching = True
            self.field_search_error = ""
        results, error = await asyncio.to_thread(
            SERVICE.search_plugin_field, key, query, refresh)
        async with self:
            if (key, query) != (self.field_search_key, self.field_search_query):
                return
            # What is already picked isn't offered again.
            picked = {option.value for item in self.skill_plugin_fields
                      if item.key == key for option in item.selected}
            self.field_search_results = [
                FieldOptionModel(**option) for option in results
                if option["value"] not in picked]
            self.field_search_error = error
            self.field_searching = False

    def add_field_option(self, key: str, value: str, label: str) -> None:
        """Pick an option; the picker stays open for the next one."""
        self.skill_plugin_fields = [
            _with_selected(item, [*item.selected,
                                  FieldOptionModel(value=value, label=label)])
            if item.key == key and all(option.value != value
                                       for option in item.selected)
            else item for item in self.skill_plugin_fields]
        self.field_search_results = [option for option in
                                     self.field_search_results
                                     if option.value != value]

    def set_tag_draft(self, key: str, value: str) -> None:
        self.tag_draft_key = key
        self.tag_draft = value

    def tag_key_down(self, key: str, pressed: str) -> None:
        """Enter turns the draft into a badge; Backspace on nothing drops one."""
        draft = self.tag_draft if self.tag_draft_key == key else ""
        if pressed == "Enter":
            tag = draft.strip()
            if tag:
                self.skill_plugin_fields = [
                    _with_tags(item, [*item.tag_values, tag])
                    if item.key == key and tag not in item.tag_values
                    else item for item in self.skill_plugin_fields]
            self.tag_draft_key, self.tag_draft = key, ""
        elif pressed == "Backspace" and not draft:
            self.skill_plugin_fields = [
                _with_tags(item, item.tag_values[:-1])
                if item.key == key else item
                for item in self.skill_plugin_fields]

    def remove_tag(self, key: str, tag: str) -> None:
        self.skill_plugin_fields = [
            _with_tags(item, [value for value in item.tag_values
                              if value != tag])
            if item.key == key else item for item in self.skill_plugin_fields]

    def remove_field_option(self, key: str, value: str) -> None:
        self.skill_plugin_fields = [
            _with_selected(item, [option for option in item.selected
                                  if option.value != value])
            if item.key == key else item for item in self.skill_plugin_fields]

    @rx.event(background=True)
    async def resolve_field_labels(self) -> None:
        """Name the picks stored without a label (typed by hand, or older).

        Asked of the plugin off the event loop, since it may call its service;
        a pick it can't name stays shown as stored.
        """
        async with self:
            slug = self.selected_skill
            unnamed = {item.key: [option.value for option in item.selected
                                  if not option.label]
                       for item in self.skill_plugin_fields if item.searchable}
        labels = {key: await asyncio.to_thread(
            SERVICE.describe_plugin_field, key, values)
            for key, values in unnamed.items() if values}
        if not any(labels.values()):
            return
        async with self:
            if self.selected_skill != slug:
                return
            self.skill_plugin_fields = [
                _with_selected(item, [
                    option.model_copy(update={"label": labels[item.key].get(
                        option.value, option.label)})
                    if not option.label else option
                    for option in item.selected])
                if labels.get(item.key) else item
                for item in self.skill_plugin_fields]

    def load_skill_conflicts(self) -> None:
        """Count the clashing skills, for the badge every page's sidebar shows."""
        try:
            self.skill_conflict_count = len(SERVICE.skill_conflicts())
        except Exception:
            self.skill_conflict_count = 0

    def load_skills(self) -> None:
        self.skills = [_skill_summary(skill)
                       for skill in SERVICE.list_skills()]
        self.skill_conflict_count = sum(
            1 for skill in self.skills if skill.conflict)
        # The editor's issue-type picker offers the work items Settings
        # configures, so a work item added there is selectable right away.
        self.skill_issue_types = list(SERVICE.issue_types())

    def create_skill(self) -> Any:
        saved, pushed, message, slug = SERVICE.create_skill(
            self.new_skill_name)
        toast = _save_toast(saved, pushed, message)
        if not saved:
            return toast
        self.new_skill_name = ""
        self.load_skills()
        return [self.edit_skill(slug), toast]

    def edit_skill(self, slug: str) -> Any:
        """Open one skill in the editor, and load the models its agent offers."""
        skill = SERVICE.load_skill(slug)
        self.editing_agents = False
        self.selected_skill = skill["slug"]
        self.skill_name = skill["name"]
        self.skill_description = skill["description"]
        self.skill_model = skill["model"]
        self.skill_effort = skill["effort"]
        self.skill_context_tier = skill["context_tier"]
        self.skill_agent = skill["agent"]
        self.model_query = ""
        self.skill_type = skill["type"]
        self.skill_cron = skill["cron"]
        self.skill_email = skill["email"]
        self.skill_sqs = skill["sqs"]
        self.skill_issue_status = skill["issue_status"]
        self.skill_issue_type = skill["issue_type"] or "story"
        self.skill_body = skill["body"]
        self.skill_extra = skill["extra"]
        self.skill_extra_enabled = bool(skill["extra"])
        self.skill_plugin = skill["plugin"]
        self.field_search_key = ""
        self.field_search_query = ""
        self.field_search_results = []
        self.field_search_error = ""
        self.tag_draft_key = ""
        self.tag_draft = ""
        self.skill_conflict = skill["conflict"]
        self.skill_plugin_fields = [
            PluginSkillField(
                **item, value=skill["plugin_fields"].get(item["key"], ""),
                selected=[FieldOptionModel(value=option.value,
                                           label=option.label)
                          for option in parse_field_options(
                              skill["plugin_fields"].get(item["key"], ""))]
                if item["searchable"] else [],
                tag_values=[line.strip() for line in skill["plugin_fields"].get(
                    item["key"], "").splitlines() if line.strip()]
                if item["tags"] else [])
            for item in SERVICE.plugin_skill_fields()]
        # The catalog on screen belongs to whichever skill was open before this
        # one, and only this agent's models can be picked for this skill.
        return [AdminState.load_agent_models, AdminState.resolve_field_labels]

    def close_skill(self) -> None:
        self.selected_skill = ""

    def save_skill(self) -> Any:
        saved, pushed, message, slug = SERVICE.save_skill({
            "slug": self.selected_skill,
            "name": self.skill_name,
            "description": self.skill_description,
            "model": self.skill_model,
            "effort": self.skill_effort,
            "context_tier": self.skill_context_tier,
            "agent": self.skill_agent,
            "type": self.skill_type,
            "cron": self.skill_cron,
            "email": self.skill_email,
            "sqs": self.skill_sqs,
            "issue_status": self.skill_issue_status,
            "issue_type": self.skill_issue_type,
            "body": self.skill_body,
            # Unchecking the box drops the fields from the frontmatter, while
            # the text stays around in case the box goes back on.
            "extra": self.skill_extra if self.skill_extra_enabled else "",
            "plugin_fields": {item.key: item.value
                              for item in self.active_plugin_fields},
        })
        if saved:
            self.selected_skill = slug
            self.load_skills()
        return _save_toast(saved, pushed, message)

    def delete_skill(self) -> Any:
        deleted, pushed, message = SERVICE.delete_skill(self.selected_skill)
        if deleted:
            self.selected_skill = ""
            self.load_skills()
        return _save_toast(deleted, pushed, message)

    def force_run_skill(self) -> Any:
        SERVICE.force_run_skill(self.selected_skill)
        return rx.toast.success("Queued to run on the next trigger tick")

    def edit_agents(self) -> None:
        self.selected_skill = ""
        self.agents_content = SERVICE.load_agents()
        self.editing_agents = True

    def open_agents_editor(self) -> Any:
        """Open the AGENTS.md editor from a page that isn't Skills."""
        self.edit_agents()
        return rx.redirect("/skills")

    def set_agents_content(self, value: str) -> None:
        self.agents_content = value

    def close_agents(self) -> None:
        self.editing_agents = False

    def save_agents(self) -> Any:
        return _save_toast(*SERVICE.save_agents(self.agents_content))

    def load_memories(self) -> None:
        self.load_coding_agent()
        if self.coding_agent == "github_copilot":
            self.memories = []
            self.selected_memory = ""
            return
        self.memories = [MemoryEntry(**entry)
                         for entry in SERVICE.list_memories()]

    def edit_memory(self, filename: str) -> None:
        self.selected_memory = filename
        self.memory_content = SERVICE.load_memory(filename)

    def set_memory_content(self, value: str) -> None:
        self.memory_content = value

    def close_memory(self) -> None:
        self.selected_memory = ""

    def save_memory(self) -> Any:
        saved, pushed, message = SERVICE.save_memory(
            self.selected_memory, self.memory_content)
        if saved:
            self.load_memories()
        return _save_toast(saved, pushed, message)

    def delete_memory(self, filename: str, raw: str) -> Any:
        deleted, pushed, message = SERVICE.delete_memory(filename, raw)
        if filename == self.selected_memory:
            self.selected_memory = ""
        self.load_memories()
        return _save_toast(deleted, pushed, message)

    def load_repositories(self) -> None:
        self.repositories = [RepositorySummary(**repository)
                             for repository in SERVICE.list_repositories()]

    def set_new_repository_url(self, value: str) -> None:
        self.new_repository_url = value

    @rx.event(background=True)
    async def add_repository(self) -> Any:
        """Clone in the background: a first clone can take minutes."""
        async with self:
            if self.adding_repository:
                return
            url = self.new_repository_url.strip()
            self.adding_repository = True
        try:
            added, message, _ = await asyncio.to_thread(
                SERVICE.add_repository, url)
        except Exception as error:
            added, message = False, str(error)
        async with self:
            self.adding_repository = False
            if added:
                self.new_repository_url = ""
                self.load_repositories()
        yield rx.toast.success(message) if added else rx.toast.error(message)

    def load_dashboard_page(self) -> Any:
        """Everything the dashboard needs, in the order it needs it.

        The setting is read first and on the main thread: the usage poll starts
        only when rotation is on, and a background event listed alongside would
        start before this one committed and find the flag still false.
        """
        settings = SERVICE.load_settings()
        self.claude_code_rotate_keys = settings.claude_code_rotate_keys
        if not self.claude_code_rotate_keys:
            self.claude_account_usage = []
        self.codex_rotate_accounts = settings.codex_rotate_accounts
        if not self.codex_rotate_accounts:
            self.codex_account_usage = []
        return [AdminState.poll_dashboard, AdminState.poll_claude_account_usage,
                AdminState.poll_codex_account_usage]

    def _refresh_dashboard(self) -> None:
        dashboard = SERVICE.dashboard()
        self.active_jobs = [_active_job(job) for job in dashboard["active"]]
        self.paused = dashboard["paused"]
        self.total_runs = dashboard["counts"]["total"]
        self.last_24h_runs = dashboard["counts"]["last_24h"]
        self.hourly_runs = dashboard["hourly"]
        self.dashboard_runs = [_run_record(run, "") for run in
                               SERVICE.recent_runs(DASHBOARD_RUNS)]

    def open_run_detail(self, run: dict[str, Any]) -> None:
        self.run_detail = RunRecord(**run)
        self.run_detail_open = True

    def open_run(self, run_id: int) -> Any:
        run = SERVICE.run(run_id)
        if run is None:
            return rx.toast.error("This run does not exist any more.")
        self.run_detail = _run_record(run, "")
        self.run_detail_open = True

    def set_run_detail_open(self, is_open: bool) -> None:
        self.run_detail_open = is_open

    def toggle_pause(self) -> Any:
        self.paused = SERVICE.set_paused(not self.paused)
        if self.paused:
            message = "New agents won't be spawned."
            if self.active_jobs:
                message += " Currently running agents will continue until completion."
            return rx.toast.info(message)

    def confirm_kill_job(self, job_id: int, label: str) -> None:
        self.kill_job_id = job_id
        self.kill_job_label = label

    def set_kill_dialog_open(self, is_open: bool) -> None:
        if not is_open:
            self.kill_job_id = 0
            self.kill_job_label = ""

    def kill_job(self) -> Any:
        job_id, label = self.kill_job_id, self.kill_job_label
        self.kill_job_id = 0
        self.kill_job_label = ""
        if not job_id:
            return None
        try:
            killed = SERVICE.kill_job(job_id)
        except Exception as error:
            return rx.toast.error(f"Could not kill the session: {error}")
        if not killed:
            return rx.toast.info("That session had already finished.")
        self._refresh_dashboard()
        return rx.toast.success(f"Killed {label}")

    def open_peep(self, job_id: int, label: str) -> None:
        self.peep_job_id = job_id
        self.peep_job_label = label
        self.peep_steps = []
        self.peep_context = ""
        self._load_peep()

    def set_peep_dialog_open(self, is_open: bool) -> None:
        if not is_open:
            self.peep_job_id = 0
            self.peep_job_label = ""
            self.peep_steps = []
            self.peep_note = ""
            self.peep_context = ""

    def refresh_peep(self) -> None:
        if self.peep_job_id:
            self._load_peep()

    def _load_peep(self) -> None:
        """Read the session's last steps, or say why there are none.

        A session that finished keeps the steps already on screen, so the
        last look at it isn't wiped by the refresh that found it gone.
        """
        try:
            peep = SERVICE.peep_job(self.peep_job_id, PEEP_STEPS)
        except Exception as error:
            self.peep_note = f"Could not read the session: {error}"
            return
        if peep is None:
            self.peep_note = ("This session has finished. Its response is "
                              "under Runs.")
            return
        if peep["entries"] is None:
            self.peep_steps = []
            self.peep_note = (f"Peep isn't available for {peep['agent']} "
                              "sessions yet.")
            return
        self.peep_steps = [PeepStep(**entry) for entry in peep["entries"]]
        self.peep_context = _context_summary(peep.get("context"))
        self.peep_note = ("" if self.peep_steps else
                          "Nothing to show yet. The agent may still be "
                          "starting up.")

    @rx.event(background=True)
    async def poll_dashboard(self) -> None:
        """Keep the dashboard live for as long as it is the page on screen.

        Elapsed times and the in-flight list only move because this rewrites
        them, so the poll belongs to the visit rather than to a flag saying
        someone once started one: a poll that ended with the page it was
        drawing is replaced by the next visit, instead of leaving a dashboard
        that never ticks again. Leaving the dashboard ends it too, rather than
        reading the database every second behind another page.
        """
        async with self:
            self.dashboard_watch += 1
            watch = self.dashboard_watch
        while True:
            async with self:
                # A later visit is polling now, or the dashboard is no longer
                # the page on screen: either way this poll is done.
                if (self.dashboard_watch != watch or self.active_route != "/"
                        or _tab_closed(self)):
                    return
                try:
                    self._refresh_dashboard()
                except Exception as error:  # ponytail: one failed read must not
                    # end the poll; the next tick draws the numbers again.
                    print(f"[admin] Failed to refresh dashboard: {error}")
            await asyncio.sleep(1)

    @rx.event(background=True)
    async def poll_claude_account_usage(self) -> None:
        """Keep the dashboard's account allowances current while it is on screen.

        A loop of its own rather than a line in the dashboard poll: that one
        redraws every second off the local database, and this is a network
        round trip per connected account. It follows the same watch, so it ends
        when the dashboard does instead of polling Anthropic behind another
        page.
        """
        async with self:
            watch = self.dashboard_watch
            enabled = self.claude_code_rotate_keys
        if not enabled:
            return
        while True:
            async with self:
                if (self.dashboard_watch != watch or self.active_route != "/"
                        or _tab_closed(self)):
                    return
                self.claude_usage_loading = not self.claude_account_usage

            try:
                measured = await asyncio.to_thread(
                    SERVICE.claude_code_account_usage)
            except Exception as error:  # noqa: BLE001 - one bad read must not
                # end the loop; the next pass draws the numbers again.
                print(f"[admin] Failed to read Claude account usage: {error}")
                measured = None

            async with self:
                self.claude_usage_loading = False
                if measured is not None:
                    self.claude_account_usage = [_usage_row(account)
                                                 for account in measured]
            await asyncio.sleep(USAGE_POLL_INTERVAL)

    @rx.event(background=True)
    async def use_claude_code_account(self, account_id: int) -> Any:
        """Make one account current and sign Claude Code in as it.

        In the background because it can be two network round trips — renewing
        the token, then reading the profile — and the dashboard redraws every
        second meanwhile. The usage rows are redrawn as soon as it lands, so
        the "in use" badge moves without waiting out the slow usage loop.
        """
        async with self:
            if self.claude_switching_account:
                return
            self.claude_switching_account = account_id

        try:
            switched, message = await asyncio.to_thread(
                SERVICE.use_claude_code_account, account_id)
            measured = await asyncio.to_thread(
                SERVICE.claude_code_account_usage)
        except Exception as error:  # noqa: BLE001 - never leave the row spinning
            switched, message = False, f"{type(error).__name__}: {error}"
            measured = None

        async with self:
            self.claude_switching_account = 0
            if measured is not None:
                self.claude_account_usage = [_usage_row(account)
                                             for account in measured]
        yield rx.toast.success(message) if switched else rx.toast.error(message)

    @rx.event(background=True)
    async def poll_codex_account_usage(self) -> None:
        """Like poll_claude_account_usage, for the Codex accounts."""
        async with self:
            watch = self.dashboard_watch
            enabled = self.codex_rotate_accounts
        if not enabled:
            return
        while True:
            async with self:
                if (self.dashboard_watch != watch or self.active_route != "/"
                        or _tab_closed(self)):
                    return
                self.codex_usage_loading = not self.codex_account_usage
            try:
                measured = await asyncio.to_thread(SERVICE.codex_account_usage)
            except Exception as error:  # noqa: BLE001 - the next pass tries again
                print(f"[admin] Failed to read Codex account usage: {error}")
                measured = None
            async with self:
                self.codex_usage_loading = False
                if measured is not None:
                    self.codex_account_usage = [_usage_row(account)
                                                for account in measured]
            await asyncio.sleep(USAGE_POLL_INTERVAL)

    @rx.event(background=True)
    async def use_codex_account(self, account_id: int) -> Any:
        """Make one account current and write it into Codex's auth.json."""
        async with self:
            if self.codex_switching_account:
                return
            self.codex_switching_account = account_id
        try:
            switched, message = await asyncio.to_thread(
                SERVICE.use_codex_account, account_id)
            measured = await asyncio.to_thread(SERVICE.codex_account_usage)
        except Exception as error:  # noqa: BLE001 - never leave the row spinning
            switched, message = False, f"{type(error).__name__}: {error}"
            measured = None
        async with self:
            self.codex_switching_account = 0
            if measured is not None:
                self.codex_account_usage = [_usage_row(account)
                                            for account in measured]
        yield rx.toast.success(message) if switched else rx.toast.error(message)

    def _fetch_runs_page(self, offset: int,
                         limit: int = RUNS_PAGE_SIZE) -> list[RunRecord]:
        """One page of runs. Reads one row past the page to learn whether more exist."""
        rows = SERVICE.recent_runs(
            limit + 1, offset, self.runs_query)
        self.runs_has_more = len(rows) > limit
        return [_run_record(run, self.runs_query) for run in rows[:limit]]

    def load_runs(self) -> None:
        """Load (or reload) the first page. Runs on every visit to /runs."""
        self.runs_loading = False
        self.runs = self._fetch_runs_page(0)

    def search_runs(self, value: str) -> Any:
        self.runs_query = value
        self.runs_loading = False
        self.runs = self._fetch_runs_page(0)
        # Keep the address the same as the search, for Back and for a reload.
        # The user can be on a different page already.
        return rx.call_script(
            "if (location.pathname.startsWith('/runs'))"
            f" history.replaceState(history.state, '', '{runs_url(value)}')")

    def load_more_runs(self) -> None:
        if self.runs_loading or not self.runs_has_more:
            return
        self.runs_loading = True
        try:
            self.runs = self.runs + self._fetch_runs_page(len(self.runs))
        finally:
            self.runs_loading = False

    @rx.event(background=True)
    async def poll_runs(self) -> None:
        """Keep recent runs current while the Runs page is on screen."""
        async with self:
            self.runs_watch += 1
            watch = self.runs_watch
            # A link can open the page with a search.
            self.runs_query = self.router.url.query_parameters.get(
                "search", self.runs_query)
        while True:
            async with self:
                if (self.runs_watch != watch or self.active_route != "/runs"
                        or _tab_closed(self)):
                    return
                try:
                    visible_count = max(RUNS_PAGE_SIZE, len(self.runs))
                    self.runs = self._fetch_runs_page(0, visible_count)
                except Exception as error:
                    print(f"[admin] Failed to refresh runs: {error}")
            await asyncio.sleep(1)

    @rx.var
    def filtered_workflow_models(self) -> list[ModelOption]:
        query = self.workflow_model_query.strip().lower()
        return [
            model for model in self.workflow_model_options
            if not query or query in f"{model.name} {model.id}".lower()
        ]

    @rx.var
    def workflow_model_label(self) -> str:
        if not self.workflow_model:
            return "Best available"
        model = _model_option(self.workflow_model_options, self.workflow_model)
        return model.name if model else self.workflow_model

    @rx.var
    def custom_workflow_model_query(self) -> str:
        query = self.workflow_model_query.strip()
        if not query or _model_option(self.workflow_model_options, query):
            return ""
        return query

    @rx.var
    def workflow_model_hint(self) -> str:
        """Which models are tried, in order, as the line under the picker."""
        names = [model or "the agent's default" for model in self.workflow_models]
        return f"Tries {', then '.join(names)}." if names else ""

    def set_workflow_model_query(self, value: str) -> None:
        self.workflow_model_query = value

    def choose_workflow_model(self, model_id: str) -> Any:
        """Save the model to generate with. The graph on screen stays as it is."""
        self.workflow_model_query = ""
        try:
            SERVICE.save_workflow_model(self.workflow_agent, model_id.strip())
        except SettingsError as error:
            return rx.toast.error(str(error))
        except OSError as error:
            return rx.toast.error(f"Could not save the model: {error}")
        self._show_workflow_model()
        return rx.toast.success(
            "Workflow model saved. Regenerate to use it.")

    def _show_workflow_model(self) -> None:
        choice = SERVICE.workflow_model_choice()
        self.workflow_agent = choice["agent"]
        self.workflow_model = choice["model"]
        self.workflow_models = choice["models"]

    @rx.event(background=True)
    async def load_workflow_model(self) -> None:
        """Show the saved model, then fetch the agent's catalog for the picker."""
        async with self:
            self._show_workflow_model()
            agent = self.workflow_agent
            self.workflow_model_query = ""
            self.workflow_model_options = []
            self.workflow_models_loading = True
        try:
            models = await asyncio.to_thread(SERVICE.list_agent_models, agent)
        except Exception:
            models = []
        async with self:
            if self.workflow_agent != agent:
                return
            self.workflow_model_options = [
                ModelOption(**model) for model in models]
            self.workflow_models_loading = False

    @rx.event(background=True)
    async def load_workflow(self, force: bool = False) -> None:
        """Show the workflow, attaching to a generation already under way.

        The generation belongs to the service, so every visit reads where it
        has got to rather than trusting a flag an earlier visit set: leaving
        the page mid-generation and coming back shows the run's own progress
        and then its graph, instead of a spinner nothing can clear.
        """
        status = SERVICE.start_workflow_generation(force)
        async with self:
            self.workflow_watch += 1
            watch = self.workflow_watch
            self.edge_menu_skills = []
            self._show_workflow(status)
        while status.running:
            await asyncio.sleep(WORKFLOW_PROGRESS_INTERVAL)
            latest = SERVICE.workflow_generation_status()
            # Inference goes minutes between the lines it reports, so most
            # polls have nothing to send.
            if latest == status:
                continue
            status = latest
            async with self:
                # A later visit is watching now; two watchers would write the
                # same vars over each other.
                if self.workflow_watch != watch:
                    return
                self._show_workflow(status)

    def _show_workflow(self, status: WorkflowGeneration) -> None:
        """Put one snapshot of the generation on the page."""
        self.workflow_error = status.error
        self.workflow_progress = list(status.progress)
        # One section per Codee work item, in the order Settings lists them,
        # so a work item added there shows up here as its own graph.
        self.workflow_sections = [
            WorkflowSection(
                issue_type=issue_type,
                title=f"{issue_type.capitalize()} workflow",
                nodes=graph.get("nodes", []),
                edges=graph.get("edges", []),
                warnings=graph.get("warnings", []),
            )
            for issue_type, graph in (status.workflow or {}).items()
        ]
        # A graph already on screen stays there while the next run confirms
        # it; only a generation with nothing to show yet gets the spinner.
        self.workflow_running = status.running
        self.workflow_loading = status.running and not self.workflow_sections

    def open_edge_menu(self, skills: list[str], x: float, y: float) -> None:
        self.edge_menu_skills = skills
        self.edge_menu_left = f"{round(x)}px"
        self.edge_menu_top = f"{round(y)}px"
        # The menu opens where the tooltip sits; leaving both up stacks two
        # panels on the same arrow.
        self.edge_tooltip_reasons = []

    def close_edge_menu(self) -> None:
        self.edge_menu_skills = []

    def show_edge_tooltip(
        self, reasons: list[str], x: float, y: float
    ) -> None:
        if self.edge_menu_skills:
            return
        self.edge_tooltip_reasons = reasons
        self.edge_tooltip_left = f"{round(x) + EDGE_TOOLTIP_OFFSET}px"
        self.edge_tooltip_top = f"{round(y) + EDGE_TOOLTIP_OFFSET}px"

    def hide_edge_tooltip(self) -> None:
        self.edge_tooltip_reasons = []

    def edit_workflow_skill(self, label: str) -> Any:
        self.edge_menu_skills = []
        slug = SERVICE.resolve_skill_slug(label)
        if not slug:
            return rx.toast.error(f"No skill found for transition '{label}'")
        self.load_skills()
        return [self.edit_skill(slug), rx.redirect("/skills")]

    def load_coding_agent(self) -> None:
        """Refresh the configured agent for the pages that branch on it.

        Only the Memory page needs this on its own: the agent decides whether
        memory lives in the repository or in a GitHub account. Everywhere else
        it arrives with the rest of the settings.
        """
        self.coding_agent = SERVICE.load_settings().coding_agent.value

    def load_settings(self) -> Any:
        settings = SERVICE.load_settings()
        self.tasks_provider = settings.tasks_provider.value
        self.coding_agent = settings.coding_agent.value
        self.github_copilot_prompt_prefix = settings.github_copilot_prompt_prefix
        self.max_parallel_agents = str(settings.max_parallel_agents)
        self.history_days = str(settings.history_days)
        self.claude_code_rotate_keys = settings.claude_code_rotate_keys
        self._cancel_claude_code_sign_in()
        self.load_claude_code_accounts()
        self.codex_rotate_accounts = settings.codex_rotate_accounts
        self.cancel_codex_sign_in()
        self.load_codex_accounts()
        jira = settings.credentials.get("jira", {})
        azure = settings.credentials.get("azure_devops", {})
        self.jira_base_url = jira.get("base_url", "")
        self.jira_account_email = jira.get("account_email", "")
        self.jira_api_token = jira.get("api_token", "")
        self.jira_project = jira.get("project", "")
        self.jira_task_filter = settings.task_filters.get("jira", "")
        self.azure_task_filter = settings.task_filters.get("azure_devops", "")
        self.azure_organization_url = azure.get("organization_url", "")
        self.azure_tenant_id = azure.get("tenant_id", "")
        self.azure_client_id = azure.get("client_id", "")
        self.azure_client_secret = azure.get("client_secret", "")
        # A fresh page load has nothing parked: what is on disk is the truth.
        self.other_work_items = {}
        self._load_work_items()
        self._drop_provider_results()
        self.load_mcp_status()
        self.load_azure_connection()
        return self._azure_callback_toast()

    def load_plugins_page(self) -> Any:
        self.plugin_sections = [_with_visibility(PluginSection(**section))
                                for section in SERVICE.plugin_sections()]
        self.plugin_errors = SERVICE.plugin_errors()
        # The outcome a plugin's sign-in callback passed back in the URL.
        params = self.router.url.query_parameters
        outcome, message = params.get("sign_in", ""), params.get("message", "")
        if outcome not in ("ok", "error"):
            return None
        toast = (rx.toast.success(message or "Signed in") if outcome == "ok"
                 else rx.toast.error(message or "Could not sign in",
                                     duration=SIGN_IN_ERROR_MS))
        # Only once: after a reload, "is on" is possibly not true any more.
        return [toast, rx.call_script(
            "history.replaceState(history.state, '', location.pathname)")]

    def start_plugin_action(self, name: str, key: str) -> Any:
        self.plugin_action_running = f"{name}:{key}"
        self.plugin_action_plugin = ""
        return AdminState.run_plugin_action

    @rx.event(background=True)
    async def run_plugin_action(self) -> None:
        """Run a card action off the event loop: it may call a remote API."""
        async with self:
            running = self.plugin_action_running
            name, _, key = running.partition(":")
            values = {item.key: item.value for section in self.plugin_sections
                      if section.name == name for item in section.fields}
        ok, message = await asyncio.to_thread(
            SERVICE.run_plugin_action, name, key, values)
        async with self:
            if self.plugin_action_running != running:
                return
            self.plugin_action_running = ""
            self.plugin_action_plugin = name
            self.plugin_action_ok = ok
            self.plugin_action_message = message

    def open_plugin_log(self, name: str, title: str) -> Any:
        self.plugin_log_name = name
        self.plugin_log_title = title
        self.plugin_log_entries = []
        self.plugin_log_open = True
        return AdminState.load_plugin_log

    def set_plugin_log_open(self, opened: bool) -> None:
        self.plugin_log_open = opened

    @rx.event(background=True)
    async def load_plugin_log(self) -> None:
        async with self:
            name = self.plugin_log_name
            self.plugin_log_loading = True
            self.plugin_log_error = ""
        entries, error = await asyncio.to_thread(SERVICE.plugin_log, name)
        async with self:
            if self.plugin_log_name != name:
                return
            self.plugin_log_entries = [PluginLogEntry(**entry)
                                       for entry in entries]
            self.plugin_log_error = error
            self.plugin_log_loading = False

    def start_plugin_sign_in(self, name: str) -> Any:
        # Unsaved settings would be what the sign-in needs (tenant, client),
        # so they are saved first.
        error = self._persist_plugin_settings(name)
        if error:
            return rx.toast.error(error)
        started, result = SERVICE.start_plugin_sign_in(name)
        if not started:
            return rx.toast.error(result)
        # Same tab, so the callback lands back on /plugins.
        return rx.redirect(result)

    def sign_out_plugin(self, name: str) -> Any:
        message = SERVICE.sign_out_plugin(name)
        self.load_plugins_page()
        return rx.toast.success(message)

    def _users_sign_in(self, name: str) -> PluginSection | None:
        """The card ``name``, if its plugin signs people in to Codee."""
        return next((section for section in self.plugin_sections
                     if section.name == name and section.signs_in_users), None)

    def _test_sign_in(self, section: PluginSection) -> Any:
        """Go to the provider. Codee uses the card's values after the sign-in."""
        try:
            started, result = SERVICE.start_sign_in_test(
                section.name, {item.key: item.value for item in section.fields},
                self.router.url.origin)
        except SettingsError as error:
            started, result = False, str(error)
        return (rx.redirect(result) if started
                else rx.toast.error(result, duration=SIGN_IN_ERROR_MS))

    def set_turn_off_open(self, opened: bool) -> None:
        self.turn_off_open = opened

    def turn_off_sign_in(self) -> Any:
        self.turn_off_open = False
        try:
            SERVICE.turn_off_sign_in(self.turn_off_name)
        except SettingsError as error:
            return rx.toast.error(str(error))
        self.load_plugins_page()
        return rx.toast.success(f"{self.turn_off_label} is off")

    def set_plugin_enabled(self, name: str, enabled: bool) -> Any:
        section = self._users_sign_in(name)
        if section and enabled:
            return self._test_sign_in(section)
        if section:
            self.turn_off_name, self.turn_off_label = name, section.label
            self.turn_off_address = SERVICE.admin_origin()
            self.turn_off_open = True
            return None
        try:
            message = SERVICE.set_plugin_enabled(name, enabled)
        except SettingsError as error:
            return rx.toast.error(str(error))
        self.load_plugins_page()
        # Its skills just came or went, and with them any conflicts.
        self.load_skill_conflicts()
        return rx.toast.success(message)

    def _persist_plugin_settings(self, name: str) -> str:
        """Write the settings of a card. Returns an error message, or '' when saved."""
        try:
            for section in self.plugin_sections:
                if section.name == name:
                    SERVICE.save_plugin_settings(
                        name, {item.key: item.value for item in section.fields})
        except SettingsError as error:
            return str(error)
        return ""

    def save_plugin_settings(self, name: str) -> Any:
        section = self._users_sign_in(name)
        # Ask the service: this page can be older than the last change.
        if section and SERVICE.plugin_http_target(name):
            return self._test_sign_in(section)
        error = self._persist_plugin_settings(name)
        return (rx.toast.error(error) if error
                else rx.toast.success(f"Saved {name} settings"))

    def set_plugin_setting(self, plugin: str, key: str, value: str) -> None:
        self.plugin_sections = [
            _with_visibility(section.model_copy(update={"fields": [
                item.model_copy(update={"value": value}) if item.key == key
                else item for item in section.fields]}))
            if section.name == plugin else section
            for section in self.plugin_sections]

    def _load_work_items(self) -> None:
        """Fill the mapping rows for the selected provider.

        From the rows parked by an earlier switch when there are any — those
        are edits the user has not saved and would not expect to lose — and
        from the saved mapping otherwise.
        """
        parked = self.other_work_items.get(self.tasks_provider)
        if parked is not None:
            self.work_items = [row.model_copy(deep=True) for row in parked]
            return
        self.work_items = [
            WorkItem(name=mapping.name, provider_types=list(mapping.types),
                     query=mapping.query,
                     mode="query" if mapping.is_query else "types",
                     fixed=mapping.name in DEFAULT_ISSUE_TYPES)
            for mapping in SERVICE.work_item_mappings(self.tasks_provider)
        ]

    def load_settings_page(self) -> Any:
        """Everything the settings page needs, in the order it needs it.

        The types are fetched *after* the load rather than beside it in
        ``on_load``: the fetch reads the credentials the load puts in state,
        and a background event listed alongside starts before the event before
        it has committed — it would find an empty form and decline to run.
        """
        events: list[Any] = [AdminState.load_work_item_types]
        toast = self.load_settings()
        # The OAuth outcome, when the browser came back from a consent screen.
        return [toast, *events] if toast is not None else events

    def load_mcp_status(self) -> None:
        """Read back whether the selected provider's MCP server is already installed."""
        self.mcp_configured = SERVICE.tasks_mcp_configured(self.tasks_provider)

    def load_azure_connection(self) -> None:
        connection = SERVICE.azure_connection()
        self.azure_connected = connection["connected"]
        self.azure_account = connection["account"]
        self.azure_expires_label = connection["expires_label"]
        self.azure_redirect_uri = SERVICE.azure_redirect_uri()

    def _azure_callback_toast(self) -> Any:
        """Surface the OAuth outcome the callback route passed back in the URL."""
        params = self.router.url.query_parameters
        outcome = params.get("azure", "")
        if not outcome:
            return None
        message = params.get("message", "")
        if outcome == "connected":
            return rx.toast.success(message or "Connected to Azure DevOps")
        return rx.toast.error(message or "Could not connect to Azure DevOps")

    def _drop_check_results(self) -> None:
        """Forget the last checks and MCP setup: they spoke for a form that just changed."""
        self.tasks_verifying = False
        self.tasks_checks = []
        self.mcp_setup_ok = False
        self.mcp_setup_message = ""

    def _drop_provider_results(self) -> None:
        """Everything on screen that was answered by the credentials just edited."""
        self._drop_check_results()
        # The fetched work item types came from the same backend the changed
        # credentials address, so they are no more current than the checks are.
        # The mapping rows themselves stay: they are the user's edit, not a
        # result, and the dropdowns keep offering whatever they already name.
        self.provider_work_item_types = []
        self.provider_work_item_types_scope = ""
        self.work_item_types_error = ""

    def set_tasks_provider(self, value: str) -> Any:
        # Park the rows on screen under the provider they were edited for, or
        # switching away and back would silently reset them to the defaults.
        self.other_work_items = {
            **self.other_work_items,
            self.tasks_provider: [row.model_copy(deep=True)
                                  for row in self.work_items],
        }
        self.tasks_provider = value
        self._load_work_items()
        self._drop_provider_results()
        self.load_mcp_status()
        # The types just cleared belong to the provider being left behind.
        return AdminState.load_work_item_types

    def set_work_item_name(self, index: int, value: str) -> None:
        self.work_items[index].name = value
        # Reflex only re-renders on assignment, not on a mutated element.
        self.work_items = list(self.work_items)

    def add_work_item_type(self, index: int, value: str) -> None:
        """Point a work item at one more of the backend's types.

        A type the row already names is dropped rather than added twice: the
        dropdown offers every type whatever a row holds, since which of them
        are still free is a per-row answer a shared list cannot give.
        """
        provider_type = value.strip()
        item = self.work_items[index]
        if not provider_type or provider_type.casefold() in {
                existing.casefold() for existing in item.provider_types}:
            return
        item.provider_types = item.provider_types + [provider_type]
        # Reflex only re-renders on assignment, not on a mutated element.
        self.work_items = list(self.work_items)

    def remove_work_item_type(self, index: int, value: str) -> None:
        item = self.work_items[index]
        item.provider_types = [provider_type
                               for provider_type in item.provider_types
                               if provider_type != value]
        self.work_items = list(self.work_items)

    def set_work_item_query(self, index: int, value: str) -> None:
        self.work_items[index].query = value
        self.work_items = list(self.work_items)

    def set_work_item_mode(self, index: int, value: str) -> None:
        """Switch one row between naming types and carrying a query.

        Both are kept: a row switched to a query and back finds its types where
        it left them, and the save is what decides which of the two is stored.
        """
        if value not in ("types", "query"):
            return
        self.work_items[index].mode = value
        self.work_items = list(self.work_items)

    def add_work_item(self) -> None:
        self.work_items = self.work_items + \
            [WorkItem(name="", provider_types=[])]

    def remove_work_item(self, index: int) -> None:
        if self.work_items[index].fixed:
            return
        self.work_items = [item for position, item
                           in enumerate(self.work_items) if position != index]

    @rx.var
    def work_item_type_options(self) -> list[str]:
        """What the mapping dropdowns offer.

        The types fetched from the backend, plus whatever the rows already
        name. Without that union a mapping saved against a project this account
        can no longer see — or one saved before the types were ever fetched —
        would render as an empty select, and the user would have no way to tell
        a lost setting from an unset one.
        """
        options = set(self.provider_work_item_types)
        options.update(provider_type.strip() for item in self.work_items
                       for provider_type in item.provider_types
                       if provider_type.strip())
        return sorted(options, key=str.casefold)

    @rx.var
    def work_item_types_hint(self) -> str:
        """The line under the mapping rows: what the dropdowns currently hold.

        Naming the scope is the point. A backend where most types live in a
        project Codee is not pointed at will offer a short list, and without
        this the only reading available is "types are missing".
        """
        if self.work_item_types_loading:
            return "This can take a moment."
        if not self.work_item_types_can_load:
            return "Connect to the provider above to list its work item types."
        if self.work_item_types_error:
            return "The dropdowns still offer the types already mapped below."
        if not self.provider_work_item_types:
            return "Loaded from the provider when the page opens."
        count = len(self.provider_work_item_types)
        scope = self.provider_work_item_types_scope
        return (f"{count} type{'' if count == 1 else 's'}"
                + (f" from {scope}" if scope else ""))

    @rx.event(background=True)
    async def load_work_item_types(self) -> None:
        """Ask the provider what its work item types are called.

        Runs on page load and on a provider switch, and again whenever the
        button is pressed. In the background because it is a network round trip
        — several, for Azure DevOps, which has to walk the organization's
        projects — and the rest of the settings page is usable while it runs.

        Failing is not an error state for the page: the dropdowns fall back to
        the names already mapped, and the message says why there is nothing new
        to pick from. That matters more now that it runs unasked — a provider
        that is unreachable must not make opening Settings look broken.
        """
        async with self:
            if self.work_item_types_loading or not self.work_item_types_can_load:
                return
            self.work_item_types_loading = True
            self.work_item_types_error = ""
            provider, credentials = self.tasks_provider, self._credentials()

        types, scope, error = await asyncio.to_thread(
            SERVICE.list_work_item_types, provider, credentials)

        async with self:
            self.provider_work_item_types = types
            self.provider_work_item_types_scope = scope
            self.work_item_types_error = error
            self.work_item_types_loading = False

    def set_coding_agent(self, value: str) -> None:
        self.coding_agent = value

    def set_github_copilot_prompt_prefix(self, value: str) -> None:
        self.github_copilot_prompt_prefix = value

    def set_max_parallel_agents(self, value: str) -> None:
        self.max_parallel_agents = value

    def set_history_days(self, value: str) -> None:
        self.history_days = value

    def set_history_question_open(self, open_: bool) -> None:
        if not open_:
            self.history_question = ""

    def set_claude_code_rotate_keys(self, value: bool) -> None:
        self.claude_code_rotate_keys = value

    def load_claude_code_accounts(self) -> None:
        self.claude_code_accounts = [ClaudeAccount(**account.__dict__)
                                     for account in SERVICE.claude_code_accounts()]

    def start_claude_code_sign_in(self) -> Any:
        """Open a sign-in: send the browser off to it, and wait for the code.

        The machine running Codee may have no browser of its own — it is a
        server as often as a laptop — so the URL is also shown, to be opened
        wherever the user actually is, and the code comes back by hand. That is
        the flow ``claude /login`` falls back to, and the only one Anthropic
        will redirect to a page rather than to a callback Codee cannot host.
        """
        authorization = SERVICE.start_claude_code_authorization()
        self._claude_code_authorization = authorization
        self.claude_code_authorize_url = authorization.url
        self.claude_code_auth_code = ""
        return rx.redirect(authorization.url, is_external=True)

    def set_claude_code_auth_code(self, value: str) -> None:
        self.claude_code_auth_code = value

    def cancel_claude_code_sign_in(self) -> None:
        self._cancel_claude_code_sign_in()

    def _cancel_claude_code_sign_in(self) -> None:
        """Drop the sign-in in flight, verifier included."""
        self._claude_code_authorization = None
        self.claude_code_authorize_url = ""
        self.claude_code_auth_code = ""
        self.claude_code_connecting = False

    @rx.event(background=True)
    async def finish_claude_code_sign_in(self) -> Any:
        """Redeem the pasted code and add the account it yields.

        In the background because it is two network round trips — the exchange,
        then asking whose account the token is — and neither should freeze the
        settings page while it happens.
        """
        async with self:
            if self.claude_code_connecting:
                return
            authorization = self._claude_code_authorization
            if authorization is None:
                yield rx.toast.error("Start the sign-in first")
                return
            pasted = self.claude_code_auth_code
            self.claude_code_connecting = True

        try:
            connected, message = await asyncio.to_thread(
                SERVICE.complete_claude_code_authorization, pasted, authorization)
        except Exception as error:  # noqa: BLE001 - never leave the page spinning
            connected, message = False, f"{type(error).__name__}: {error}"

        async with self:
            self.claude_code_connecting = False
            if connected:
                # The code is single-use, so a sign-in that worked is over
                # whether or not the user closes the box.
                self._cancel_claude_code_sign_in()
                self.load_claude_code_accounts()
        yield rx.toast.success(message) if connected else rx.toast.error(message)

    def disconnect_claude_code_account(self, account_id: int) -> Any:
        SERVICE.disconnect_claude_code_account(account_id)
        self.load_claude_code_accounts()
        return rx.toast.success("Account disconnected")

    def set_codex_rotate_accounts(self, value: bool) -> None:
        self.codex_rotate_accounts = value

    def load_codex_accounts(self) -> None:
        self.codex_accounts = [ClaudeAccount(**account.__dict__)
                               for account in SERVICE.codex_accounts()]

    def start_codex_sign_in(self) -> Any:
        """Open the ChatGPT sign-in, and wait for the pasted callback address."""
        authorization = SERVICE.start_codex_authorization()
        self._codex_authorization = authorization
        self.codex_authorize_url = authorization.url
        self.codex_auth_code = ""
        return rx.redirect(authorization.url, is_external=True)

    def set_codex_auth_code(self, value: str) -> None:
        self.codex_auth_code = value

    def cancel_codex_sign_in(self) -> None:
        self._codex_authorization = None
        self.codex_authorize_url = ""
        self.codex_auth_code = ""
        self.codex_connecting = False

    @rx.event(background=True)
    async def finish_codex_sign_in(self) -> Any:
        async with self:
            if self.codex_connecting:
                return
            authorization = self._codex_authorization
            if authorization is None:
                yield rx.toast.error("Start the sign-in first")
                return
            pasted = self.codex_auth_code
            self.codex_connecting = True
        try:
            connected, message = await asyncio.to_thread(
                SERVICE.complete_codex_authorization, pasted, authorization)
        except Exception as error:  # noqa: BLE001 - never leave the page spinning
            connected, message = False, f"{type(error).__name__}: {error}"
        async with self:
            self.codex_connecting = False
            if connected:
                self.cancel_codex_sign_in()
                self.load_codex_accounts()
        yield rx.toast.success(message) if connected else rx.toast.error(message)

    def disconnect_codex_account(self, account_id: int) -> Any:
        SERVICE.disconnect_codex_account(account_id)
        self.load_codex_accounts()
        return rx.toast.success("Account disconnected")

    def set_jira_base_url(self, value: str) -> None:
        self.jira_base_url = value
        self._drop_provider_results()

    def set_jira_account_email(self, value: str) -> None:
        self.jira_account_email = value
        self._drop_provider_results()

    def set_jira_api_token(self, value: str) -> None:
        self.jira_api_token = value
        self._drop_provider_results()

    def set_jira_project(self, value: str) -> None:
        self.jira_project = value
        self._drop_provider_results()

    def set_jira_task_filter(self, value: str) -> None:
        self.jira_task_filter = value
        # Only the checks: the filter narrows the query, it does not change
        # which backend answers it, so the fetched work item types still stand.
        self._drop_check_results()

    def set_azure_task_filter(self, value: str) -> None:
        self.azure_task_filter = value
        self._drop_check_results()

    def set_azure_organization_url(self, value: str) -> None:
        self.azure_organization_url = value
        self._drop_provider_results()

    def set_azure_tenant_id(self, value: str) -> None:
        self.azure_tenant_id = value
        self._drop_provider_results()

    def set_azure_client_id(self, value: str) -> None:
        self.azure_client_id = value
        self._drop_provider_results()

    def set_azure_client_secret(self, value: str) -> None:
        self.azure_client_secret = value
        self._drop_provider_results()

    @rx.var
    def azure_can_connect(self) -> bool:
        """Everything the authorization request and the later queries need."""
        return all(value.strip() for value in (
            self.azure_organization_url,
            self.azure_client_id, self.azure_client_secret))

    @rx.var
    def tasks_can_verify(self) -> bool:
        """Whether a real pull is worth attempting with what's on the form.

        Every field the provider reads has to be filled in, and Azure DevOps
        additionally needs the OAuth consent — without it the check could only
        ever report "not connected", which the status line above already says.
        """
        if self.tasks_provider == "jira":
            return all(value.strip() for value in (
                self.jira_base_url, self.jira_account_email,
                self.jira_api_token, self.jira_project))
        return self.azure_can_connect and self.azure_connected

    @rx.var
    def work_item_types_can_load(self) -> bool:
        """Whether the provider can be asked what its work item types are.

        The same reach the task pull needs, minus JIRA's project key: without
        one the listing falls back to every type defined on the site, which is
        still a better dropdown than an empty one.
        """
        if self.tasks_provider == "jira":
            return all(value.strip() for value in (
                self.jira_base_url, self.jira_account_email,
                self.jira_api_token))
        return self.azure_can_connect and self.azure_connected

    @rx.var
    def mcp_can_setup(self) -> bool:
        """Whether the selected provider can describe its MCP server yet.

        Less than the pull needs in both cases. mcp-atlassian doesn't take a
        project key — the agent searches and updates issues wherever they live
        rather than polling one project — and the Azure DevOps server takes only
        the organization, since it signs in through the Azure CLI rather than
        through the app registration.
        """
        if self.tasks_provider == "jira":
            return all(value.strip() for value in (
                self.jira_base_url, self.jira_account_email,
                self.jira_api_token))
        return bool(self.azure_organization_url.strip())

    def _query_language(self) -> str:
        """What the selected provider calls its query language."""
        return "WIQL" if self.tasks_provider == "azure_devops" else "JQL"

    @rx.var
    def task_filter_label(self) -> str:
        """Named after the language it has to be written in, not after Codee."""
        return ("Custom WIQL" if self.tasks_provider == "azure_devops"
                else "Custom JQL")

    @rx.var
    def work_item_query_label(self) -> str:
        """The second way to select a work item, named after its language.

        "Advanced" because it is: it replaces the type list with a condition
        nothing here can check, and gets it wrong loudly rather than quietly —
        a clause the backend rejects fails that work item's whole query.
        """
        return ("WIQL (Advanced)" if self.tasks_provider == "azure_devops"
                else "JQL (Advanced)")

    @rx.var
    def work_item_query_placeholder(self) -> str:
        """An example in the provider's own language, so the box is self-explaining."""
        if self.tasks_provider == "azure_devops":
            return ("[System.WorkItemType] = 'Bug' "
                    "AND [System.Tags] CONTAINS 'codee'")
        return 'issuetype = Bug AND labels = "codee"'

    @rx.var
    def mcp_provider_label(self) -> str:
        return ("Azure DevOps" if self.tasks_provider == "azure_devops"
                else "Jira")

    @rx.var
    def mcp_button_label(self) -> str:
        """Re-running is how stale credentials in the file get replaced."""
        return (f"Setup {self.mcp_provider_label} MCP again"
                if self.mcp_configured
                else f"Setup {self.mcp_provider_label} MCP")

    @rx.var
    def mcp_missing_hint(self) -> str:
        if self.tasks_provider == "jira":
            return "Fill in base URL, API Token Owner Email and API token first."
        return "Fill in the organization URL first."

    def setup_tasks_mcp(self) -> None:
        """Write the provider's MCP server into the project's .mcp.json.

        Synchronous, unlike the connection check: this only touches a local file,
        and the result should be on screen by the time the click lands.
        """
        self.mcp_setup_ok, self.mcp_setup_message = SERVICE.setup_tasks_mcp(
            self.tasks_provider, self._credentials())
        self.load_mcp_status()

    @rx.event(background=True)
    async def verify_tasks_connection(self) -> Any:
        """Run the provider checks with the credentials on the form.

        In the background because none of it is quick: the provider allows
        itself 30s per request, and the MCP check runs a whole coding agent. The
        whole list goes up at once and each row is filled in as its check
        finishes, so the wait is spent looking at what is still running rather
        than at nothing. Nothing is saved — verifying shouldn't commit anything.
        """
        async with self:
            if self.tasks_verifying or not self.tasks_can_verify:
                return
            self.tasks_verifying = True
            self.tasks_checks = pending_checks([])
            provider, credentials = self.tasks_provider, self._credentials()
            # Verified as it stands on the form, so a filter the backend
            # refuses is caught here rather than by the first silent poll.
            task_filter = self._task_filter()

        # A generator, so nothing has run yet: each next() is one check, and the
        # thread keeps the page responsive while it does.
        checks = SERVICE.verify_tasks_connection(
            provider, credentials, task_filter)
        done: list[CheckResult] = []
        failure = ""
        try:
            while (result := await asyncio.to_thread(next, checks, None)) is not None:
                done.append(check_result(result))
                async with self:
                    self.tasks_checks = pending_checks(done)
        except Exception as error:
            failure = str(error)
        async with self:
            self.tasks_verifying = False
            # Whatever the generator stopped short of is dropped rather than
            # left spinning: a run that yielded one check has only one to show.
            self.tasks_checks = done + ([CheckResult(
                name="Verification failed", status="failed", message=failure)]
                if failure else [])

    def connect_azure_devops(self) -> Any:
        """Save the app registration, then hand the browser to Entra ID for consent.

        Saving first is what makes the callback work: it arrives as its own HTTP
        request and reads the client secret back off disk to exchange the code.
        """
        if not self.azure_can_connect:
            return rx.toast.error(
                "Fill in organization URL, client ID and client secret first.")
        error = self._persist_settings()
        if error:
            return rx.toast.error(error)
        started, result = SERVICE.start_azure_authorization()
        if not started:
            return rx.toast.error(result)
        # Same tab, so the callback lands back on /settings once consent is done.
        return rx.redirect(result)

    def disconnect_azure_devops(self) -> Any:
        SERVICE.disconnect_azure()
        self._drop_provider_results()
        self.load_azure_connection()
        return rx.toast.success("Disconnected from Azure DevOps")

    def _credentials(self) -> dict[str, str]:
        """The selected provider's credentials as they stand on the form."""
        if self.tasks_provider == "jira":
            return {
                "base_url": self.jira_base_url,
                "account_email": self.jira_account_email,
                "api_token": self.jira_api_token,
                "project": self.jira_project,
            }
        return {
            "organization_url": self.azure_organization_url,
            "tenant_id": self.azure_tenant_id,
            "client_id": self.azure_client_id,
            "client_secret": self.azure_client_secret,
        }

    def _task_filter(self) -> str:
        """The selected provider's custom query clause as it stands on the form."""
        if self.tasks_provider == "jira":
            return self.jira_task_filter
        return self.azure_task_filter

    def _persist_settings(self, history_days: int | None = None) -> str:
        """Write the settings to disk. Returns an error message, or '' when saved.

        ``history_days`` is ``None`` to keep the saved period.
        """
        try:
            parallel_agents = int(self.max_parallel_agents)
        except ValueError:
            return "Max parallel tasks must be a number"
        for item in self.work_items:
            # Only the page knows a row is in query mode while its query is
            # still empty; saved, it would silently become a types row.
            if item.mode == "query" and not item.query.strip():
                name = item.name.strip().lower() or "the new work item"
                return f"Write the {self._query_language()} for '{name}'"
        work_items, work_item_queries, error = normalize_work_items(
            # A row in types mode saves no query, which is what makes a stored
            # query mean "this work item is selected by one".
            [(item.name, list(item.provider_types),
              item.query if item.mode == "query" else "")
             for item in self.work_items])
        if error:
            return error
        try:
            SERVICE.save_settings(
                self.tasks_provider,
                self.coding_agent,
                parallel_agents,
                self._credentials(),
                work_items,
                work_item_queries,
                self._task_filter(),
                self.claude_code_rotate_keys,
                self.github_copilot_prompt_prefix,
                history_days,
                codex_rotate_accounts=self.codex_rotate_accounts,
            )
        except SettingsError as error:
            return str(error)
        # Saving is what picks the first account when rotation has just been
        # switched on, so the badge has to be redrawn from what that decided.
        self.load_claude_code_accounts()
        self.load_codex_accounts()
        return ""

    def save_settings(self) -> Any:
        days = self._history_days()
        if days is None:
            return rx.toast.error(
                f"Enter a whole number from 1 to {HISTORY_DAYS_MAX}.")
        if days < SERVICE.load_settings().history_days:
            runs, tasks = SERVICE.old_history(days)
            if runs or tasks:
                cutoff = datetime.now(timezone.utc) - timedelta(days=days)
                self.history_question = (
                    f"Codee will delete {_count(runs, 'run')} and the history "
                    f"of {_count(tasks, 'task')} that are older than "
                    f"{cutoff.day} {cutoff:%b %Y}.")
                return None
        return self.save_settings_and_delete()

    def save_settings_and_delete(self) -> Any:
        """Save, also a shorter period. The executor then deletes the older rows."""
        self.history_question = ""
        error = self._persist_settings(self._history_days())
        return rx.toast.error(error) if error else rx.toast.success("Settings saved")

    def _history_days(self) -> int | None:
        try:
            days = int(self.history_days.strip())
        except ValueError:
            return None
        return days if 1 <= days <= HISTORY_DAYS_MAX else None

    def open_agent_test(self) -> Any:
        self.agent_test_input = ""
        self.agent_test_session_id = ""
        self.agent_test_messages = []
        self.agent_test_sending = False
        self.agent_test_generation += 1
        self.agent_test_model = ""
        self.agent_test_models = []
        self.agent_test_model_query = ""
        self.agent_test_open = True
        return AdminState.load_agent_test_models

    def set_agent_test_open(self, open_: bool) -> None:
        self.agent_test_open = open_
        if not open_:
            self.agent_test_generation += 1
            self.agent_test_sending = False

    def set_agent_test_input(self, value: str) -> None:
        self.agent_test_input = value

    def set_agent_test_model_query(self, value: str) -> None:
        self.agent_test_model_query = value

    def choose_agent_test_model(self, model_id: str) -> None:
        self.agent_test_model = model_id.strip()
        self.agent_test_model_query = ""

    @rx.event(background=True)
    async def load_agent_test_models(self) -> None:
        async with self:
            agent = self.coding_agent
            self.agent_test_models_loading = True
        try:
            models = await asyncio.to_thread(SERVICE.list_agent_models, agent)
        except Exception:
            models = []
        async with self:
            if self.coding_agent != agent:
                return
            self.agent_test_models = [ModelOption(**model) for model in models]
            self.agent_test_models_loading = False

    @rx.event(background=True)
    async def send_agent_test_message(self) -> Any:
        async with self:
            message = self.agent_test_input.strip()
            if not message or self.agent_test_sending:
                return
            agent = self.coding_agent
            session_id = self.agent_test_session_id
            model = self.agent_test_model
            generation = self.agent_test_generation
            self.agent_test_input = ""
            self.agent_test_sending = True
            self.agent_test_messages = [
                *self.agent_test_messages,
                ConversationMessage(role="user", content=message),
            ]
        try:
            response, session_id = await asyncio.to_thread(
                SERVICE.test_agent_conversation,
                agent,
                message,
                session_id,
                model,
            )
        except Exception as error:
            async with self:
                if self.agent_test_generation == generation:
                    self.agent_test_sending = False
            yield rx.toast.error(f"The coding agent failed: {error}")
            return
        async with self:
            if self.agent_test_generation != generation:
                return
            self.agent_test_session_id = session_id
            self.agent_test_messages = [
                *self.agent_test_messages,
                ConversationMessage(role="assistant", content=response),
            ]
            self.agent_test_sending = False


ACCENT = "var(--codee-accent)"
ACCENT_DEEP = "var(--codee-accent-deep)"
BORDER = "1px solid var(--codee-border)"
# Keeps the transition tooltip clear of the pointer it follows.
EDGE_TOOLTIP_OFFSET = 14
MUTED = "var(--codee-muted)"
SURFACE = "var(--codee-surface)"
PAGE_BACKGROUND = "var(--codee-page-background)"
NAV_BACKGROUND = "var(--codee-nav-background)"
TEXT = "var(--codee-text)"
HOVER = "var(--codee-hover)"
ACTIVE = "var(--codee-active)"
GRID = "var(--codee-grid)"
SUBTLE_ICON = "var(--codee-subtle-icon)"
RUNNING_BACKGROUND = "var(--codee-running-background)"
RUNNING_GLOW = "var(--codee-running-glow)"
MONO = "IBM Plex Mono, monospace"
# Corner brackets with an open palm and a spark; fills use currentColor so the
# mark takes the colour of the badge it sits in.
LOGO = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" style="display:block" aria-hidden="true" fill="none" viewBox="6 6 36 36"><path fill="currentColor" d="M7.5 14.9V7.5H14.9V10.5H10.5V14.9Z"></path><path fill="currentColor" d="M40.5 14.9V7.5H33.1V10.5H37.5V14.9Z"></path><path fill="currentColor" d="M7.5 33.1V40.5H14.9V37.5H10.5V33.1Z"></path><path fill="currentColor" d="M40.5 33.1V40.5H33.1V37.5H37.5V33.1Z"></path><g fill="currentColor"><rect x="19.9" y="16.4" width="2.85" height="10" rx="1.425"></rect><rect x="23.3" y="14.75" width="2.85" height="11" rx="1.425"></rect><rect x="26.7" y="15.6" width="2.85" height="10.5" rx="1.425"></rect><rect x="30.1" y="17.9" width="2.85" height="9" rx="1.425"></rect><path d="M32.95 24.6V28C32.95 31 30.6 33.25 27.6 33.25H25.6C23 33.25 18.71 28.21 17.29 26.52Q16.2 25.22 15.11 23.92A1.425 1.425 0 0 1 17.29 22.08Q18.6 23.64 19.9 25.19V24.6Z"></path></g><path fill="currentColor" d="M16 15.3Q16.69 16.91 18.3 17.6Q16.69 18.29 16 19.9Q15.31 18.29 13.7 17.6Q15.31 16.91 16 15.3Z"></path></svg>'
)
# The logo on the accent-blue badge, inline so the favicon needs no binary asset.
FAVICON = (
    "data:image/svg+xml;base64,"
    "PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAz"
    "MiAzMiI+PHJlY3Qgd2lkdGg9IjMyIiBoZWlnaHQ9IjMyIiByeD0iNiIgZmlsbD0iIzJmNmZk"
    "NiIvPjxzdmcgeD0iMyIgeT0iMyIgd2lkdGg9IjI2IiBoZWlnaHQ9IjI2IiB2aWV3Qm94PSI2"
    "IDYgMzYgMzYiPjxwYXRoIGZpbGw9IiNmZmYiIGQ9Ik03LjUgMTQuOVY3LjVIMTQuOVYxMC41"
    "SDEwLjVWMTQuOVoiPjwvcGF0aD48cGF0aCBmaWxsPSIjZmZmIiBkPSJNNDAuNSAxNC45Vjcu"
    "NUgzMy4xVjEwLjVIMzcuNVYxNC45WiI+PC9wYXRoPjxwYXRoIGZpbGw9IiNmZmYiIGQ9Ik03"
    "LjUgMzMuMVY0MC41SDE0LjlWMzcuNUgxMC41VjMzLjFaIj48L3BhdGg+PHBhdGggZmlsbD0i"
    "I2ZmZiIgZD0iTTQwLjUgMzMuMVY0MC41SDMzLjFWMzcuNUgzNy41VjMzLjFaIj48L3BhdGg+"
    "PGcgZmlsbD0iI2ZmZiI+PHJlY3QgeD0iMTkuOSIgeT0iMTYuNCIgd2lkdGg9IjIuODUiIGhl"
    "aWdodD0iMTAiIHJ4PSIxLjQyNSI+PC9yZWN0PjxyZWN0IHg9IjIzLjMiIHk9IjE0Ljc1IiB3"
    "aWR0aD0iMi44NSIgaGVpZ2h0PSIxMSIgcng9IjEuNDI1Ij48L3JlY3Q+PHJlY3QgeD0iMjYu"
    "NyIgeT0iMTUuNiIgd2lkdGg9IjIuODUiIGhlaWdodD0iMTAuNSIgcng9IjEuNDI1Ij48L3Jl"
    "Y3Q+PHJlY3QgeD0iMzAuMSIgeT0iMTcuOSIgd2lkdGg9IjIuODUiIGhlaWdodD0iOSIgcng9"
    "IjEuNDI1Ij48L3JlY3Q+PHBhdGggZD0iTTMyLjk1IDI0LjZWMjhDMzIuOTUgMzEgMzAuNiAz"
    "My4yNSAyNy42IDMzLjI1SDI1LjZDMjMgMzMuMjUgMTguNzEgMjguMjEgMTcuMjkgMjYuNTJR"
    "MTYuMiAyNS4yMiAxNS4xMSAyMy45MkExLjQyNSAxLjQyNSAwIDAgMSAxNy4yOSAyMi4wOFEx"
    "OC42IDIzLjY0IDE5LjkgMjUuMTlWMjQuNloiPjwvcGF0aD48L2c+PHBhdGggZmlsbD0iI2Zm"
    "ZiIgZD0iTTE2IDE1LjNRMTYuNjkgMTYuOTEgMTguMyAxNy42UTE2LjY5IDE4LjI5IDE2IDE5"
    "LjlRMTUuMzEgMTguMjkgMTMuNyAxNy42UTE1LjMxIDE2LjkxIDE2IDE1LjNaIj48L3BhdGg+"
    "PC9zdmc+PC9zdmc+"
)


def nav_link(label: str, icon: str | None, href: str,
             alert: rx.Component | None = None,
             is_group: bool = False) -> rx.Component:
    # A group opens its first page, and that page has the mark.
    is_active = (rx.Var.create(False) if is_group
                 else AdminState.active_route == href)
    return rx.link(
        rx.hstack(*([rx.icon(icon, size=17)] if icon else []), rx.text(
            label), *([rx.spacer(), alert] if alert is not None else []),
            spacing="3", align="center", width="100%"),
        href=href,
        aria_current=rx.cond(is_active, "page", ""),
        color=rx.cond(is_active, ACCENT, TEXT),
        background=rx.cond(is_active, ACTIVE, "transparent"),
        font_weight=rx.cond(is_active, "600", "500"),
        padding="0.6rem 0.75rem",
        border_radius="6px",
        _hover={"background": rx.cond(is_active, ACTIVE, HOVER),
                "color": ACCENT},
        text_decoration="none",
        width=rx.breakpoints(initial="auto", lg="100%"),
    )


def settings_links() -> rx.Component:
    return rx.fragment(
        nav_link("Settings", "settings", "/settings", is_group=True),
        rx.flex(
            nav_link("General", None, "/settings"),
            nav_link("Integrations", None, INTEGRATIONS_ROUTE),
            role="group", aria_label="Settings",
            direction=rx.breakpoints(initial="row", lg="column"),
            gap="0.2rem",
            margin_left=rx.breakpoints(initial="0", lg="1.25rem"),
            padding_left=rx.breakpoints(initial="0", lg="0.5rem"),
            border_left=rx.breakpoints(initial="none", lg=BORDER)))


def user_block() -> rx.Component:
    """Who is signed in, and "Sign out". Nothing while no plugin signs users in."""
    return rx.cond(
        AdminState.signed_in_user != "",
        rx.hstack(
            rx.icon("circle-user-round", size=17, color=SUBTLE_ICON,
                    flex_shrink="0"),
            rx.text(AdminState.signed_in_user, title=AdminState.signed_in_user,
                    font_size="0.82rem", color=MUTED, overflow="hidden",
                    text_overflow="ellipsis", white_space="nowrap",
                    min_width="0", flex="1"),
            rx.tooltip(
                # Not a form: Reflex stops the normal submit of each form.
                rx.icon_button(
                    rx.icon("log-out", size=16),
                    on_click=rx.call_script(
                        f"fetch('{SIGN_OUT_PATH}', {{method: 'POST'}})"
                        ".finally(() => location.assign('/'))"),
                    variant="ghost", color=TEXT, margin="0",
                    aria_label="Sign out"),
                content="Sign out"),
            spacing="2", align="center", width="100%",
            # At the bottom of the window, also on a long page.
            margin_top=rx.breakpoints(initial="0", lg="auto"),
            position=rx.breakpoints(initial="static", lg="sticky"),
            bottom="1.5rem", background=NAV_BACKGROUND))


def footer_link(label: str, href: str) -> rx.Component:
    return rx.link(label, href=href, is_external=True, color=MUTED,
                   text_decoration="underline", text_underline_offset="2px",
                   _hover={"color": ACCENT})


def footer() -> rx.Component:
    return rx.flex(
        rx.text("Codee is developed by ",
                footer_link("FuseBase", "https://thefusebase.com")),
        rx.text("·", aria_hidden="true"),
        footer_link("Source code on GitHub",
                    "https://github.com/fusebase-dev/codee"),
        gap="0.5rem",
        wrap="wrap",
        align="center",
        color=MUTED,
        font_size="0.8rem",
        padding_top="1rem",
        border_top=BORDER,
    )


def shell(content: rx.Component, full_height: bool = False) -> rx.Component:
    """The menu and the page next to it.

    ``full_height`` is for a page that scrolls inside itself: it has the height
    of the window and no footer.
    """
    if full_height:
        # On a small screen the menu is the first row. In a very low window the
        # page keeps a usable height, and the window scrolls.
        size = {"height": "100dvh", "rows": rx.breakpoints(
            initial="auto minmax(20rem, 1fr)", lg="minmax(20rem, 1fr)")}
        body = [rx.box(content, flex="1", width="100%", min_height="0",
                       display="flex")]
    else:
        size = {"min_height": "100vh"}
        body = [rx.box(content, flex="1", width="100%"), footer()]
    return rx.box(
        rx.grid(
            rx.box(
                rx.vstack(
                    rx.hstack(
                        rx.box(rx.html(LOGO), color="white", background=ACCENT, width="2rem",
                               height="2rem", flex_shrink="0",
                               display="grid", place_items="center",
                               border_radius="6px", font_weight="700",
                               font_size="1.1rem", line_height="1"),
                        rx.text("Codee", font_size="1.1rem",
                                font_weight="700"),
                        rx.spacer(),
                        # Shown for whatever agent is configured: the viewer is
                        # pointed at by CODEE_SESSION_VIEWER_URL, and every agent
                        # now reports the session it actually ran under.
                        rx.cond(
                            AdminState.session_viewer != "",
                            rx.tooltip(
                                rx.link(
                                    rx.icon_button(
                                        rx.icon("square-terminal", size=18),
                                        variant="ghost",
                                        color=TEXT,
                                        # Ghost buttons carry negative margins
                                        # in Radix; reset so it lines up with
                                        # the theme toggle.
                                        margin="0",
                                        aria_label="Open session viewer",
                                    ),
                                    href=AdminState.session_viewer,
                                    is_external=True,
                                    # An inline link sits on the text baseline,
                                    # lifting the button above its neighbour.
                                    display="flex",
                                ),
                                content="Open session viewer",
                            ),
                        ),
                        rx.color_mode.button(
                            position="static",
                            variant="soft",
                            aria_label="Toggle color mode",
                        ),
                        spacing="3",
                        align="center",
                        width="100%",
                    ),
                    rx.flex(
                        nav_link("Dashboard", "layout-dashboard", "/"),
                        nav_link("Chat", "message-square", CHAT_ROUTE),
                        nav_link("Skills", "blocks", "/skills", rx.cond(
                            AdminState.skill_conflict_count > 0,
                            rx.badge(AdminState.skill_conflict_count,
                                     color_scheme="red", variant="solid",
                                     radius="full",
                                     title="Skills that conflict as work item "
                                           "triggers"))),
                        nav_link("Plugins", "plug", "/plugins"),
                        nav_link("Workflow", "git-branch", "/workflow"),
                        nav_link("Memory", "notebook-text", "/memory"),
                        nav_link("Repositories", "folder-git-2",
                                 "/repositories"),
                        settings_links(),
                        direction=rx.breakpoints(initial="row", lg="column"),
                        wrap="wrap",
                        gap="0.2rem",
                        width="100%",
                    ),
                    user_block(),
                    spacing="6",
                    align="start",
                    width="100%",
                ),
                # The list gets the full height, so the user is at the bottom.
                display="flex",
                # A long email must not make the page wider.
                min_width="0",
                padding=rx.breakpoints(initial="1rem", lg="1.5rem"),
                border_right=rx.breakpoints(initial="none", lg=BORDER),
                border_bottom=rx.breakpoints(initial=BORDER, lg="none"),
                background=NAV_BACKGROUND,
                min_height=rx.breakpoints(initial="auto", lg="100vh"),
            ),
            rx.box(*body,
                   padding=rx.breakpoints(
                       initial="1.25rem", md="2rem", xl="3rem"),
                   display="flex", flex_direction="column", gap="3rem",
                   min_width="0", max_width="1440px", width="100%"),
            columns=rx.breakpoints(initial="1fr", lg="230px minmax(0, 1fr)"),
            **size,
        ),
        background=PAGE_BACKGROUND,
        color=TEXT,
        font_family="IBM Plex Sans, sans-serif",
        style={
            "--codee-accent": rx.color_mode_cond("#2f6fd6", "#8b6cf0"),
            # The darker half of the accent pairing, for filled marks
            # that should recede behind the interactive blue (step markers).
            "--codee-accent-deep": rx.color_mode_cond("#232c9b", "#6e56cf"),
            "--codee-border": rx.color_mode_cond("#dbe1ec", "#262724"),
            "--codee-muted": rx.color_mode_cond("#5d687f", "#9c9d96"),
            "--codee-surface": rx.color_mode_cond("#ffffff", "#1b1c19"),
            "--codee-page-background": rx.color_mode_cond("#f2f5fb", "#151613"),
            "--codee-nav-background": rx.color_mode_cond("#f7f9fd", "#181915"),
            "--codee-text": rx.color_mode_cond("#1b2440", "#ecece9"),
            "--codee-hover": rx.color_mode_cond("#edf3fc", "#20211e"),
            "--codee-active": rx.color_mode_cond("#e0eafb", "#272824"),
            "--codee-grid": rx.color_mode_cond("#e2e7f1", "#262724"),
            "--codee-subtle-icon": rx.color_mode_cond("#8e99b0", "#6c6e67"),
            "--codee-error": rx.color_mode_cond("#b42318", "#ff9592"),
            "--codee-warning-background": rx.color_mode_cond("#fff5ed", "#33200f"),
            "--codee-warning-border": rx.color_mode_cond("#e26128", "#f5854a"),
            # Yellow marks the statuses waiting on a person rather than on
            # Codee, kept clear of the orange warning pair so a hand-off does
            # not read as something having gone wrong.
            "--codee-human-background": rx.color_mode_cond("#fdf4c8", "#3a3211"),
            "--codee-human-border": rx.color_mode_cond("#d1a207", "#e8c33c"),
            # Tint reserved for in-flight work, so a live run reads at a glance.
            "--codee-running-background": rx.color_mode_cond("#eff4fd", "#1c1a26"),
            "--codee-running-glow": rx.color_mode_cond(
                "rgba(47, 111, 214, 0.16)", "rgba(139, 108, 240, 0.18)"),
            "color_scheme": "light dark",
        },
    )


def page_header(title: str, description: str) -> rx.Component:
    return rx.vstack(
        rx.heading(title, size="7", letter_spacing="0"),
        rx.text(description, color=MUTED, font_size="0.95rem"),
        spacing="1",
        align="start",
        margin_bottom="2rem",
    )


def empty_state(icon: str, text: str) -> rx.Component:
    return rx.center(
        rx.vstack(rx.icon(icon, size=28, color=SUBTLE_ICON), rx.text(text, color=MUTED),
                  spacing="3", align="center"),
        border="1px dashed var(--codee-border)",
        min_height="10rem",
        width="100%",
    )


def live_dot(size: str = "0.6rem") -> rx.Component:
    """Accent dot with an expanding halo: the "this is live right now" marker."""
    return rx.box(
        rx.box(position="absolute", inset="0", border_radius="50%", background=ACCENT,
               animation="codee-ping 1.8s cubic-bezier(0, 0, 0.2, 1) infinite"),
        rx.box(position="absolute", inset="0",
               border_radius="50%", background=ACCENT),
        class_name="codee-live-dot",
        position="relative",
        width=size,
        height=size,
        flex_shrink="0",
    )


def elapsed_pill(label: rx.Var | str) -> rx.Component:
    return rx.hstack(
        rx.icon("timer", size=14, color=ACCENT),
        rx.text(label, font_family=MONO,
                font_size="0.85rem", font_weight="500"),
        spacing="2",
        align="center",
        flex_shrink="0",
        padding="0.2rem 0.6rem",
        background=SURFACE,
        border=BORDER,
        border_radius="999px",
    )


def running_agent_line(job: ActiveJob) -> rx.Component:
    """Who is running the prompt: the coding agent, and the model it was given.

    Sits under the prompt rather than beside it so a long prompt keeps the whole
    first line to itself. A run whose agent went unrecorded — a row written
    before the columns existed — shows nothing at all instead of a blank label.
    """
    return rx.cond(
        (job.agent != "") | (job.model != ""),
        rx.hstack(
            rx.cond(
                job.agent != "",
                rx.hstack(rx.icon("bot", size=13, color=SUBTLE_ICON),
                          rx.text(job.agent, color=MUTED, font_size="0.78rem"),
                          spacing="1", align="center"),
            ),
            rx.cond(
                job.model != "",
                rx.code(job.model, font_size="0.7rem", color_scheme="gray"),
            ),
            spacing="2",
            align="center",
            width="100%",
        ),
    )


def active_prompt(job: ActiveJob) -> rx.Component:
    """The prompt the run was given, with the work item it names linked.

    The link opens the item in the tasks provider in a new tab, so following it
    never takes the dashboard — and the live list it is drawing — off screen.
    """
    return rx.text(
        job.prompt_prefix,
        rx.cond(
            job.task_url != "",
            rx.link(job.task_key, href=job.task_url, is_external=True,
                    color=ACCENT, text_decoration="underline"),
        ),
        font_weight="600", font_family=MONO, font_size="0.9rem",
        max_width="100%", overflow="hidden", text_overflow="ellipsis",
        white_space="nowrap", custom_attrs={"title": job.message},
    )


def active_job_row(job: ActiveJob) -> rx.Component:
    return rx.flex(
        live_dot(),
        rx.vstack(
            rx.flex(active_prompt(job),
                    history_button(job.history_key, variant="ghost", margin="0"),
                    align="center", wrap="wrap", gap="0 0.5rem", width="100%"),
            running_agent_line(job),
            spacing="1",
            align="start",
            # On a phone, the time and the buttons go below the prompt.
            flex="1 1 12rem",
            min_width="0",
        ),
        elapsed_pill(job.elapsed_label),
        rx.cond(
            job.viewer_url != "",
            rx.link(rx.icon("external-link", size=16), href=job.viewer_url, is_external=True,
                    aria_label="View session", color=ACCENT, display="flex",
                    align_items="center"),
        ),
        rx.icon_button(
            rx.icon("eye", size=14),
            size="1", variant="ghost",
            aria_label="Peep at session", title="Peep at session",
            on_click=AdminState.open_peep(job.id, job.message),
        ),
        rx.icon_button(
            rx.icon("square", size=14),
            size="1", variant="ghost", color_scheme="red",
            aria_label="Kill session", title="Kill session",
            on_click=AdminState.confirm_kill_job(job.id, job.message),
        ),
        gap="0.85rem",
        align="center",
        wrap="wrap",
        padding="0.85rem 1rem",
        background=RUNNING_BACKGROUND,
        border=BORDER,
        border_left=f"3px solid {ACCENT}",
        border_radius="4px",
        width="100%",
    )


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}" + ("" if number == 1 else "s")


def history_settings() -> rx.Component:
    """Settings, Advanced: how long the history stays, and its question."""
    provider = AdminState.mcp_provider_label
    return rx.box(
        rx.heading("Advanced", size="4", margin_bottom="1rem"),
        field("Keep history for",
              rx.hstack(
                  rx.input(value=AdminState.history_days,
                           on_change=AdminState.set_history_days,
                           type="number", min=1, max=HISTORY_DAYS_MAX,
                           step=1, width="7rem"),
                  rx.text("days"),
                  align="center", spacing="2"),
              rx.text("Once a day Codee deletes older runs and the history of "
                      "tasks with no moves in this time. ", provider,
                      " is not changed.", color=MUTED, font_size="0.82rem")),
        rx.alert_dialog.root(
            rx.alert_dialog.content(
                rx.alert_dialog.title("Delete older history?"),
                rx.alert_dialog.description(AdminState.history_question),
                rx.text("You cannot undo this. ", provider, " is not changed.",
                        color=MUTED, font_size="0.85rem", margin_top="0.75rem"),
                rx.hstack(
                    rx.alert_dialog.cancel(rx.button(
                        "Cancel", variant="soft", color_scheme="gray")),
                    rx.alert_dialog.action(rx.button(
                        "Save and delete", color_scheme="red",
                        on_click=AdminState.save_settings_and_delete)),
                    spacing="3", justify="end", margin_top="1.25rem",
                    width="100%"),
                max_width="27rem"),
            open=AdminState.history_question != "",
            on_open_change=AdminState.set_history_question_open),
        padding="1.25rem", background=SURFACE, border=BORDER, width="100%")


def kill_job_dialog() -> rx.Component:
    """One confirmation for every row, bound to the session it was opened for."""
    return rx.alert_dialog.root(
        rx.alert_dialog.content(
            rx.alert_dialog.title("Kill session"),
            rx.alert_dialog.description(
                "This stops ", rx.text.strong(AdminState.kill_job_label),
                " right away. Whatever the agent was in the middle of is left "
                "as it is, and the run is logged as killed."),
            rx.text(
                "Cron, email and SQS runs are not retried. An issue that is "
                "still in its trigger status is picked up again on the next "
                "poll, so pause first if you don't want that.",
                color=MUTED, font_size="0.85rem", margin_top="0.75rem"),
            rx.hstack(
                rx.alert_dialog.cancel(rx.button("Cancel", variant="soft",
                                                 color_scheme="gray")),
                rx.alert_dialog.action(rx.button("Kill session", color_scheme="red",
                                                 on_click=AdminState.kill_job)),
                spacing="3", justify="end", margin_top="1.25rem", width="100%"),
            max_width="27rem"),
        open=AdminState.kill_job_id != 0,
        on_open_change=AdminState.set_kill_dialog_open,
    )


def peep_step(step: PeepStep) -> rx.Component:
    """One step: what kind it is and when, then what the agent wrote or ran.

    Thinking and replies are markdown, with raw HTML and math off as on the
    Runs page. A tool call is one line of code.
    """
    return rx.vstack(
        rx.hstack(
            rx.badge(
                rx.match(step.kind, ("thinking", "Thinking"),
                         ("tool", "Tool call"), "Message"),
                color_scheme=rx.match(step.kind, ("thinking", "gray"),
                                      ("tool", "blue"), "green"),
                variant="soft"),
            rx.cond(step.timestamp != "",
                    rx.text(local_datetime(step.timestamp), color=MUTED,
                            font_size="0.75rem")),
            spacing="2", align="center"),
        rx.cond(
            step.kind == "tool",
            rx.code(step.text, font_family=MONO, font_size="0.8rem",
                    white_space="pre-wrap", overflow_wrap="anywhere",
                    width="100%", color_scheme="gray"),
            rx.box(rx.markdown(step.text, use_raw=False, use_math=False,
                               use_katex=False),
                   color=rx.cond(step.kind == "thinking", MUTED, TEXT),
                   font_style=rx.cond(step.kind == "thinking", "italic",
                                      "normal"),
                   font_size="0.88rem", width="100%", overflow_x="auto")),
        spacing="1", align="start", width="100%",
        padding_bottom="0.75rem", border_bottom=BORDER,
    )


def peep_dialog() -> rx.Component:
    """The last steps of one running session, read again on Refresh."""
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title("Peep"),
            rx.dialog.description(
                rx.text(AdminState.peep_job_label, font_family=MONO,
                        font_size="0.85rem", overflow="hidden",
                        text_overflow="ellipsis", white_space="nowrap"),
                color=MUTED),
            rx.cond(AdminState.peep_context != "",
                    rx.text(AdminState.peep_context, color=MUTED,
                            font_size="0.8rem", margin_top="0.35rem")),
            rx.vstack(
                rx.foreach(AdminState.peep_steps, peep_step),
                rx.cond(AdminState.peep_note != "",
                        rx.text(AdminState.peep_note, color=MUTED,
                                font_size="0.85rem")),
                spacing="3", width="100%", max_height="60vh",
                overflow_y="auto", margin_top="1rem", padding_right="0.25rem"),
            rx.hstack(
                rx.button(rx.icon("refresh-cw", size=14), "Refresh",
                          variant="soft", on_click=AdminState.refresh_peep),
                rx.dialog.close(rx.button("Close", variant="soft",
                                          color_scheme="gray")),
                spacing="3", justify="end", margin_top="1.25rem",
                width="100%"),
            max_width="48rem"),
        open=AdminState.peep_job_id != 0,
        on_open_change=AdminState.set_peep_dialog_open,
    )


def running_tile() -> rx.Component:
    """Stat tile that lights up while sessions are in flight."""
    running = AdminState.active_jobs.length()
    is_running = running > 0
    return rx.box(
        rx.hstack(rx.text("Running now", color=MUTED),
                  rx.cond(is_running, live_dot("0.5rem")),
                  spacing="2", align="center"),
        rx.heading(running, size="8", color=rx.cond(is_running, ACCENT, TEXT)),
        padding="1.25rem",
        background=rx.cond(is_running, RUNNING_BACKGROUND, SURFACE),
        border=rx.cond(is_running, f"1px solid {ACCENT}", BORDER),
    )


def running_panel() -> rx.Component:
    """Live sessions panel — accent-lit while anything is in flight, quiet when idle."""
    running = AdminState.active_jobs.length()
    is_running = running > 0
    return rx.box(
        rx.hstack(
            rx.cond(is_running, live_dot("0.55rem")),
            rx.heading("Currently running", size="4"),
            rx.cond(
                is_running,
                rx.box(running, color=ACCENT, background=RUNNING_BACKGROUND,
                       border=f"1px solid {ACCENT}", border_radius="999px",
                       padding="0.05rem 0.55rem", font_size="0.8rem", font_weight="600",
                       font_family=MONO, class_name="codee-breathe",
                       animation="codee-breathe 2.4s ease-in-out infinite"),
            ),
            rx.spacer(),
            rx.cond(
                is_running | ~AdminState.paused,
                rx.button(
                    rx.cond(AdminState.paused,
                            rx.icon("play", size=15),
                            rx.icon("pause", size=15)),
                    rx.cond(AdminState.paused, "Unpause", "Pause"),
                    variant="outline",
                    color_scheme=rx.cond(AdminState.paused, "green", "gray"),
                    on_click=AdminState.toggle_pause,
                ),
            ),
            spacing="3",
            align="center",
            width="100%",
            margin_bottom="0.9rem",
        ),
        rx.cond(
            is_running,
            rx.vstack(rx.foreach(AdminState.active_jobs, active_job_row),
                      spacing="2", width="100%"),
            rx.cond(
                AdminState.paused,
                rx.hstack(
                    rx.icon("pause", size=16, color=SUBTLE_ICON),
                    rx.text("All work is on pause right now.", color=MUTED),
                    rx.button(rx.icon("play", size=15), "Unpause",
                              variant="outline", color_scheme="green",
                              on_click=AdminState.toggle_pause),
                    spacing="3", align="center", flex_wrap="wrap",
                ),
                rx.hstack(rx.icon("moon", size=16, color=SUBTLE_ICON),
                          rx.text("No sessions running right now.", color=MUTED),
                          spacing="2", align="center"),
            ),
        ),
        kill_job_dialog(),
        peep_dialog(),
        padding="1.25rem",
        background=SURFACE,
        border=rx.cond(is_running, f"1px solid {ACCENT}", BORDER),
        box_shadow=rx.cond(is_running, f"0 0 0 4px {RUNNING_GLOW}", "none"),
        width="100%",
    )


def usage_meter(label: str, percent: rx.Var, resets: rx.Var) -> rx.Component:
    """One window's allowance: how much is gone, and when it comes back.

    A bar rather than a number alone, because the only question anyone asks of
    this is "how close is it?" — and an amber-then-red bar answers that before
    the percentage is read.
    """
    known = percent >= 0
    return rx.vstack(
        rx.hstack(
            rx.text(label, color=MUTED, font_size="0.75rem"),
            rx.spacer(),
            rx.text(rx.cond(known, percent.to_string() + "%", "\u2014"),
                    font_size="0.75rem", font_family=MONO,
                    color=rx.cond(percent >= 100, "var(--red-11)", TEXT)),
            spacing="2", align="center", width="100%"),
        rx.progress(
            value=rx.cond(known, percent, 0), max=100, size="1",
            color_scheme=rx.cond(percent >= 100, "red",
                                 rx.cond(percent >= 80, "amber", "green")),
            width="100%"),
        # Only worth the line when the window is actually under pressure: a
        # reset time on an account at 4% is noise.
        rx.cond(
            (resets != "") & (percent >= 80),
            rx.text("resets ", local_datetime(resets), color=MUTED,
                    font_size="0.68rem"),
            rx.fragment()),
        spacing="1", width="100%")


def claude_account_usage_row(account: ClaudeAccount) -> rx.Component:
    """One account on the dashboard: who it is, and what it has left."""
    return account_usage_row(
        account, AdminState.claude_switching_account,
        AdminState.use_claude_code_account,
        "Make this the account Claude Code runs on, and write its credentials "
        "into Claude Code's config")


def codex_account_usage_row(account: ClaudeAccount) -> rx.Component:
    return account_usage_row(
        account, AdminState.codex_switching_account,
        AdminState.use_codex_account,
        "Make this the account Codex runs on, and write it into Codex's "
        "auth.json")


def account_usage_row(account: ClaudeAccount, switching: Any, use: Any,
                      use_title: str) -> rx.Component:
    """One account on the dashboard, for Claude Code or Codex."""
    return rx.box(
        rx.hstack(
            rx.cond(account.in_use, live_dot("0.45rem"), rx.fragment()),
            rx.text(rx.cond(account.label != "", account.label,
                            "Account " + account.id.to_string()),
                    font_size="0.85rem",
                    font_weight=rx.cond(account.in_use, "600", "400"),
                    color=rx.cond(account.in_use, ACCENT, TEXT),
                    overflow="hidden", text_overflow="ellipsis",
                    white_space="nowrap"),
            rx.cond(account.in_use,
                    rx.badge("in use", color_scheme="green", variant="soft",
                             flex_shrink="0"),
                    rx.fragment()),
            rx.cond(account.needs_reconnect,
                    rx.badge("sign in again", color_scheme="amber",
                             variant="soft", flex_shrink="0"),
                    rx.fragment()),
            rx.spacer(),
            # Not on the live one, and not on one that cannot be signed in
            # with: there is nothing to switch to in either case.
            rx.cond(
                account.in_use | account.needs_reconnect,
                rx.fragment(),
                rx.button(
                    "Set current", type="button", size="1", variant="soft",
                    flex_shrink="0",
                    loading=switching == account.id,
                    disabled=switching != 0,
                    title=use_title,
                    on_click=lambda: use(account.id))),
            spacing="2", align="center", width="100%",
            margin_bottom="0.6rem"),
        rx.cond(
            account.usage_error != "",
            rx.text(account.usage_error, color=MUTED, font_size="0.75rem",
                    font_style="italic"),
            rx.grid(
                usage_meter("Session", account.session_percent,
                            account.session_resets),
                usage_meter("This week", account.weekly_percent,
                            account.weekly_resets),
                # Top-aligned: a stretched cell stretches its bar into a
                # thick block when the other meter shows a reset line.
                columns=rx.breakpoints(initial="1", sm="2"), gap="1rem",
                align_items="start", width="100%")),
        padding="0.85rem",
        border=rx.cond(account.in_use, f"1px solid {ACCENT}", BORDER),
        background=rx.cond(account.in_use, RUNNING_BACKGROUND,
                           PAGE_BACKGROUND),
        width="100%")


def claude_accounts_panel() -> rx.Component:
    """What each connected Claude account has left, and which one is live.

    Only on the page when rotation is on — with it off there is one account and
    it is whatever the machine is signed in as, which this panel could not name
    and would have nothing to say about.
    """
    return accounts_panel("Claude accounts", AdminState.claude_account_usage,
                          AdminState.claude_usage_loading,
                          claude_account_usage_row)


def codex_accounts_panel() -> rx.Component:
    """The same panel for the ChatGPT accounts Codex rotates between."""
    return accounts_panel("Codex (ChatGPT) accounts",
                          AdminState.codex_account_usage,
                          AdminState.codex_usage_loading,
                          codex_account_usage_row)


def accounts_panel(title: str, rows: Any, loading: Any,
                   row: Any) -> rx.Component:
    return rx.box(
        rx.hstack(
            rx.heading(title, size="4"),
            rx.cond(loading, rx.spinner(size="1"), rx.fragment()),
            spacing="3", align="center", width="100%",
            margin_bottom="0.9rem"),
        rx.cond(
            rows,
            rx.vstack(rx.foreach(rows, row), spacing="2", width="100%"),
            rx.hstack(
                rx.icon("circle-user-round", size=16, color=SUBTLE_ICON),
                rx.text(rx.cond(loading,
                                "Reading each account's allowance\u2026",
                                "No accounts connected yet."), color=MUTED),
                spacing="2", align="center")),
        padding="1.25rem", background=SURFACE, border=BORDER, width="100%")


def run_status_badge(run: RunRecord) -> rx.Component:
    return rx.badge(run.status, color_scheme=rx.cond(
        run.status == "succeeded", "green",
        rx.cond(run.status == "killed", "gray", "red")))


def run_tile(run: RunRecord) -> rx.Component:
    """A run in brief for the dashboard grid; its details open in a dialog."""
    has_details = ((run.user_message != "") | (run.response != "")
                   | (run.debug_logs != ""))
    clamp = {"display": "-webkit-box", "-webkit-box-orient": "vertical",
             "overflow": "hidden"}
    return rx.vstack(
        rx.hstack(
            rx.text(run.skill_name, font_weight="600", overflow="hidden",
                    text_overflow="ellipsis", white_space="nowrap",
                    min_width="0", flex="1"),
            run_status_badge(run),
            spacing="2", align="center", width="100%"),
        rx.hstack(
            rx.badge(run.trigger_type, variant="outline"),
            rx.text(run.relative_age_label, " \u00b7 ", run.duration_label,
                    color=MUTED, font_size="0.8rem", font_family=MONO),
            spacing="2", align="center", wrap="wrap"),
        # The work item the prompt names opens in the tasks provider's tab.
        rx.text(run.preview_prefix,
                rx.cond(run.preview_task_url != "", rx.link(
                    run.task_key, href=run.preview_task_url,
                    is_external=True, color=ACCENT,
                    text_decoration="underline")),
                color=MUTED, font_size="0.9rem",
                style={**clamp, "-webkit-line-clamp": "3"}),
        rx.cond(run.error != "", rx.text(
            run.error, color="#b42318", font_size="0.85rem",
            style={**clamp, "-webkit-line-clamp": "2"})),
        rx.spacer(),
        rx.hstack(
            rx.cond(has_details, rx.button(
                rx.icon("info", size=14), "Run info", variant="soft",
                size="1", on_click=AdminState.open_run_detail(run))),
            history_button(run.history_key, variant="soft"),
            rx.spacer(),
            rx.cond(run.viewer_url != "", rx.link(
                rx.icon("external-link", size=16), href=run.viewer_url,
                is_external=True, aria_label="View session", color=ACCENT)),
            align="center", width="100%"),
        spacing="2", align="start", height="100%", min_width="0",
        padding="1rem", background=SURFACE, border=BORDER)


def run_detail_dialog() -> rx.Component:
    run = AdminState.run_detail
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title(rx.hstack(rx.text(run.skill_name),
                                      run_status_badge(run),
                                      spacing="3", align="center")),
            rx.dialog.description(
                rx.text(local_datetime(run.ended_at), " \u00b7 ",
                        run.duration_label, " \u00b7 Thread ID: ",
                        run.session_id, font_family=MONO,
                        font_size="0.8rem"),
                color=MUTED),
            rx.cond(run.error != "", rx.text(
                run.error, color="#b42318", font_size="0.85rem",
                margin_top="0.75rem")),
            rx.box(run_details(run), max_height="65vh", overflow_y="auto",
                   margin_top="1rem", padding_right="0.25rem", width="100%"),
            rx.hstack(
                rx.cond(run.viewer_url != "", rx.link(
                    rx.button(rx.icon("external-link", size=14),
                              "View session", variant="soft"),
                    href=run.viewer_url, is_external=True)),
                rx.dialog.close(rx.button("Close", variant="soft",
                                          color_scheme="gray")),
                spacing="3", justify="end", margin_top="1.25rem",
                width="100%"),
            # The dialog has no trigger, so Radix does not know where the
            # focus was.
            custom_attrs={
                "onOpenAutoFocus": rx.Var(
                    "(event) => { event.target.opener = document.activeElement; }"),
                "onCloseAutoFocus": rx.Var(
                    "(event) => { event.preventDefault();"
                    " event.target.opener?.focus(); }")},
            max_width="56rem"),
        open=AdminState.run_detail_open,
        on_open_change=AdminState.set_run_detail_open,
    )


def recent_runs_panel() -> rx.Component:
    """The latest runs; the full, searchable history stays on /runs."""
    return rx.vstack(
        rx.heading("Recent runs", size="4"),
        rx.cond(
            AdminState.dashboard_runs.length() > 0,
            rx.vstack(
                rx.grid(
                    rx.foreach(AdminState.dashboard_runs, run_tile),
                    columns=rx.breakpoints(initial="1", md="2", lg="3"),
                    gap="1rem", width="100%"),
                rx.link(rx.button("Show more", variant="soft", width="100%"),
                        href="/runs", width="100%"),
                spacing="3", width="100%"),
            empty_state("history", "No runs recorded yet.")),
        run_detail_dialog(),
        spacing="3", align="start", width="100%")


def dashboard_page() -> rx.Component:
    return shell(rx.vstack(
        page_header(
            "Dashboard", "Run activity and live agent sessions."),
        dashboard_chat(),
        # Before the rest, because it is the only part of this page that answers
        # "what is happening right now"; the counts and the chart are history.
        running_panel(),
        rx.cond(AdminState.claude_code_rotate_keys,
                claude_accounts_panel(), rx.fragment()),
        rx.cond(AdminState.codex_rotate_accounts,
                codex_accounts_panel(), rx.fragment()),
        recent_runs_panel(),
        rx.grid(
            rx.box(rx.text("Total runs", color=MUTED), rx.heading(AdminState.total_runs, size="8"),
                   padding="1.25rem", background=SURFACE, border=BORDER),
            rx.box(rx.text("Last 24 hours", color=MUTED), rx.heading(AdminState.last_24h_runs, size="8"),
                   padding="1.25rem", background=SURFACE, border=BORDER),
            running_tile(),
            columns=rx.breakpoints(initial="1", sm="2", lg="3"), gap="1rem", width="100%"),
        rx.box(
            rx.heading("Last 24 hours by hour",
                       size="4", margin_bottom="1rem"),
            rx.recharts.bar_chart(
                rx.recharts.cartesian_grid(
                    stroke_dasharray="3 3", stroke=GRID),
                rx.recharts.x_axis(data_key="hour", tick={"fontSize": 11}),
                rx.recharts.y_axis(allow_decimals=False,
                                   tick={"fontSize": 11}),
                rx.recharts.tooltip(),
                rx.recharts.bar(data_key="runs", fill=ACCENT,
                                radius=[3, 3, 0, 0]),
                data=AdminState.hourly_runs,
                width="100%", height=280,
            ),
            padding="1.25rem", background=SURFACE, border=BORDER, width="100%"),
        spacing="5", align="start", width="100%",
    ))


def chat_page() -> rx.Component:
    return shell(chat_view(), full_height=True)


def skill_card(skill: SkillSummary) -> rx.Component:
    return rx.vstack(
        rx.hstack(rx.heading(skill.name, size="4", class_name="skill-card-title"),
                  rx.cond(skill.plugin != "",
                          rx.badge(rx.icon("plug", size=12), skill.plugin,
                                   color_scheme="gray", variant="soft",
                                   title="Installed by a plugin; read-only")),
                  rx.badge(skill.type, color_scheme="blue", variant="soft"),
                  class_name="skill-card-head", width="100%"),
        rx.text(skill.description, color=MUTED, font_size="0.9rem",
                title=skill.description, class_name="skill-card-description"),
        rx.cond(skill.conflict != "", conflict_callout(skill.conflict)),
        rx.hstack(
            rx.icon("bot", size=14, color=SUBTLE_ICON),
            rx.text(skill.agent, color=MUTED, font_size="0.82rem"),
            rx.cond(skill.model != "",
                    rx.code(skill.model, font_size="0.72rem",
                            color_scheme="gray")),
            rx.cond(skill.effort != "",
                    rx.code(skill.effort, font_size="0.72rem",
                            color_scheme="gray")),
            rx.cond(skill.context_tier != "",
                    rx.code(skill.context_tier, font_size="0.72rem",
                            color_scheme="gray", title="Context window")),
            spacing="2", align="center", width="100%",
            class_name="skill-card-meta"),
        rx.cond(
            skill.issue_status != "",
            rx.hstack(
                rx.badge(skill.issue_type, color_scheme="blue",
                         variant="outline"),
                rx.icon("circle-dot", size=14, color=SUBTLE_ICON),
                rx.text(skill.issue_status, color=MUTED,
                        font_size="0.82rem", title=skill.issue_status),
                spacing="2", align="center", width="100%",
                background=HOVER, padding="0.55rem 0.65rem",
                border_radius="4px", class_name="skill-card-trigger",
            ),
        ),
        rx.button(rx.cond(skill.plugin != "", rx.icon("eye", size=15),
                          rx.icon("pencil", size=15)),
                  rx.cond(skill.plugin != "", "View", "Edit"), variant="soft",
                  on_click=AdminState.edit_skill(skill.slug), width="100%",
                  class_name="skill-card-action"),
        class_name="skill-card", spacing="3", align="start", width="100%")


def agents_card() -> rx.Component:
    return rx.vstack(
        rx.hstack(rx.heading(AGENTS_FILE, size="4", class_name="skill-card-title"),
                  rx.badge("always on", color_scheme="gray", variant="soft"),
                  class_name="skill-card-head", width="100%"),
        rx.text("Plain-text instructions every coding-agent run loads. Cannot be deleted.",
                color=MUTED, font_size="0.9rem", class_name="skill-card-description"),
        rx.button(rx.icon("pencil", size=15), "Edit", variant="soft",
                  on_click=AdminState.edit_agents, width="100%",
                  class_name="skill-card-action"),
        class_name="skill-card", spacing="3", align="start", width="100%")


def agents_editor() -> rx.Component:
    return rx.vstack(
        rx.hstack(rx.button(rx.icon("arrow-left", size=16), "Back", variant="ghost",
                            on_click=AdminState.close_agents),
                  rx.heading(AGENTS_FILE, size="4"), rx.spacer(),
                  rx.button(rx.icon("save", size=16), f"Save {AGENTS_FILE}",
                            on_click=AdminState.save_agents),
                  spacing="3", align="center", width="100%"),
        rx.text("Edited as plain text, without skill frontmatter.",
                color=MUTED, font_size="0.85rem"),
        rx.text_area(value=AdminState.agents_content, on_change=AdminState.set_agents_content,
                     width="100%", min_height="32rem", font_family="IBM Plex Mono, monospace"),
        spacing="4", align="start", width="100%")


def credential_hint(provider: TasksProvider, key: str) -> rx.Component | None:
    """The shared explanation for one provider field, as muted help text.

    Read from ``TASKS_PROVIDER_FIELDS`` rather than written here, so the
    settings page and `codee-agent init` explain a field the same way.
    """
    hint = credential_field(provider, key).hint
    if not hint:
        return None
    return rx.text(hint, color=MUTED, font_size="0.8rem")


def field(label: str, control: rx.Component, hint: rx.Component | None = None) -> rx.Component:
    children = [rx.text(label, font_weight="600",
                        font_size="0.85rem"), control]
    if hint is not None:
        children.append(hint)
    return rx.vstack(*children, spacing="2", align="start", width="100%")


def agent_picker() -> rx.Component:
    """Which agent runs this skill, or the default one from Settings.

    The model picker beside it lists that agent's models, so picking here
    decides what can be picked there.
    """
    return field(
        "Agent",
        rx.select(AGENT_OPTIONS, value=AdminState.skill_agent_label,
                  on_change=AdminState.set_skill_agent, width="100%"),
        rx.text(AdminState.skill_agent_hint, color=MUTED, font_size="0.82rem"))


def model_picker() -> rx.Component:
    """Which of the picked agent's models runs this skill."""
    return field(
        "Model",
        model_select(
            label=AdminState.skill_model_label,
            query=AdminState.model_query,
            set_query=AdminState.set_model_query,
            custom_query=AdminState.custom_model_query,
            choose=AdminState.choose_model,
            options=AdminState.filtered_models,
            loading=AdminState.models_loading),
        rx.text(
            rx.cond(AdminState.skill_model == "",
                    "Runs on whatever that agent defaults to.",
                    rx.fragment("Saved as ", rx.code(AdminState.skill_model),
                                " in the skill frontmatter.")),
            color=MUTED, font_size="0.82rem"))


def effort_picker() -> rx.Component:
    """Reasoning effort for the picked model, shown only when it takes one."""
    return rx.cond(
        AdminState.skill_effort_options.length() > 0,
        rx.box(field(
            AdminState.skill_effort_label,
            rx.select.root(
                rx.select.trigger(width="100%"),
                rx.select.content(
                    rx.cond(AdminState.skill_effort_has_default,
                            rx.select.item(
                                AdminState.skill_effort_default_label,
                                value=EFFORT_DEFAULT)),
                    rx.foreach(AdminState.skill_effort_choices,
                               lambda choice: rx.select.item(
                                   choice[1], value=choice[0]))),
                value=AdminState.skill_effort_value,
                on_change=AdminState.set_skill_effort),
            rx.text(
                rx.cond(
                    AdminState.skill_effort == "",
                    rx.cond(AdminState.skill_effort_has_default,
                            "Runs at the model's own effort.",
                            "Runs on the default tier."),
                    rx.cond(
                        AdminState.skill_effort_unlisted,
                        rx.fragment(
                            rx.code(AdminState.skill_effort),
                            " isn't listed for this model, so the agent may "
                            "reject it."),
                        rx.fragment("Saved as ",
                                    rx.code("effort: ",
                                            AdminState.skill_effort),
                                    " in the skill frontmatter."))),
                color=MUTED, font_size="0.82rem")),
               flex="1", min_width="0"))


def context_picker() -> rx.Component:
    """Context window for the picked model, shown only when it offers a choice."""
    return rx.cond(
        AdminState.skill_context_choices.length() > 0,
        rx.box(field(
            "Context window",
            rx.select.root(
                rx.select.trigger(width="100%"),
                rx.select.content(
                    rx.foreach(AdminState.skill_context_choices,
                               lambda choice: rx.select.item(
                                   choice[1], value=choice[0]))),
                value=AdminState.skill_context_value,
                on_change=AdminState.set_skill_context_tier),
            rx.text(
                rx.cond(
                    AdminState.skill_context_tier == "",
                    "Uses the default window for this agent and model.",
                    rx.fragment("Saved as ",
                                rx.code("x-codee-context-tier: ",
                                        AdminState.skill_context_tier),
                                " in the skill frontmatter.")),
                color=MUTED, font_size="0.82rem")),
               flex="1", min_width="0"))


def delete_skill_dialog() -> rx.Component:
    return rx.alert_dialog.root(
        rx.alert_dialog.trigger(
            rx.button(rx.icon("trash-2", size=16), "Delete skill",
                      variant="outline", color_scheme="red")),
        rx.alert_dialog.content(
            rx.alert_dialog.title("Delete skill"),
            rx.alert_dialog.description(
                "This permanently deletes ", rx.text.strong(
                    AdminState.selected_skill),
                " and pushes the removal to Git. This cannot be undone."),
            rx.hstack(
                rx.alert_dialog.cancel(rx.button("Cancel", variant="soft",
                                                 color_scheme="gray")),
                rx.alert_dialog.action(rx.button("Delete skill", color_scheme="red",
                                                 on_click=AdminState.delete_skill)),
                spacing="3", justify="end", margin_top="1.25rem", width="100%"),
            max_width="27rem"),
    )


def field_chip(key: rx.Var, option: FieldOptionModel,
               removable: bool = True) -> rx.Component:
    """One pick, by its label; the stored value is in the tooltip."""
    return rx.badge(
        rx.cond(option.label != "", option.label, option.value),
        *([rx.icon("x", size=13, cursor="pointer",
                   aria_label="Remove",
                   on_click=AdminState.remove_field_option(
                       key, option.value).stop_propagation)]
          if removable else []),
        title=option.value, variant="soft", color_scheme="indigo", size="2",
        radius="full", gap="0.35rem", max_width="100%")


def field_search_results(item: PluginSkillField) -> rx.Component:
    return rx.cond(
        AdminState.field_searching,
        rx.hstack(rx.spinner(size="1"),
                  rx.text("Searching…", color=MUTED, font_size="0.82rem"),
                  spacing="2", align="center", padding="0.5rem"),
        rx.cond(
            AdminState.field_search_error != "",
            rx.callout(AdminState.field_search_error, icon="circle-alert",
                       color_scheme="red", size="1", width="100%"),
            rx.cond(
                AdminState.field_search_results.length() > 0,
                rx.scroll_area(
                    rx.vstack(
                        rx.foreach(
                            AdminState.field_search_results,
                            lambda option: rx.button(
                                rx.hstack(rx.icon("plus", size=14),
                                          rx.text(option.label,
                                                  font_size="0.85rem"),
                                          spacing="2", align="center"),
                                variant="ghost", color_scheme="gray",
                                width="100%", justify_content="start",
                                padding="0.45rem 0.6rem",
                                on_click=AdminState.add_field_option(
                                    item.key, option.value, option.label))),
                        spacing="1", width="100%"),
                    type="auto", scrollbars="vertical", max_height="16rem",
                    width="100%"),
                rx.text("Nothing found.", color=MUTED, font_size="0.82rem",
                        padding="0.5rem"))))


def field_picker(item: PluginSkillField) -> rx.Component:
    """A searchable field: the picks as chips, and a search to add more.

    Clicking the box opens the search; picking keeps it open, so several can
    be added in a row. A plugin's own read-only skill shows the chips only.
    """
    chips = rx.foreach(item.selected,
                       lambda option: field_chip(item.key, option))
    box = rx.flex(
        chips,
        rx.cond(item.selected.length() == 0,
                rx.text(item.placeholder, color=MUTED, font_size="0.88rem")),
        rx.spacer(),
        rx.icon("search", size=15, color=SUBTLE_ICON),
        gap="0.4rem", wrap="wrap", align="center", width="100%",
        min_height="2.4rem", padding="0.35rem 0.6rem", border=BORDER,
        border_radius="4px", background=SURFACE, cursor="pointer")
    return rx.cond(
        AdminState.skill_plugin != "",
        rx.flex(rx.foreach(item.selected,
                           lambda option: field_chip(item.key, option, False)),
                gap="0.4rem", wrap="wrap", width="100%"),
        rx.popover.root(
            rx.popover.trigger(box),
            rx.popover.content(
                rx.vstack(
                    rx.hstack(
                        rx.input(placeholder="Search…",
                                 value=AdminState.field_search_query,
                                 on_change=lambda query:
                                     AdminState.search_field(item.key, query),
                                 debounce_timeout=350, auto_focus=True,
                                 width="100%"),
                        rx.tooltip(
                            rx.icon_button(
                                rx.icon("refresh-cw", size=14),
                                variant="soft", color_scheme="gray",
                                aria_label="Refresh the list",
                                loading=AdminState.field_searching,
                                on_click=AdminState.refresh_field_search(
                                    item.key)),
                            content="Refresh the list"),
                        spacing="2", align="center", width="100%"),
                    field_search_results(item),
                    spacing="2", width="100%"),
                style={"width": "var(--radix-popover-trigger-width)"}),
            on_open_change=lambda opened: AdminState.open_field_search(
                item.key, opened)))


def choice_select(choices: rx.Var, value: rx.Var, on_change: Any) -> rx.Component:
    return rx.select.root(
        rx.select.trigger(width="100%"),
        rx.select.content(rx.foreach(
            choices, lambda choice: rx.select.item(choice.label,
                                                   value=choice.value))),
        value=value, on_change=on_change, width="100%")


def tags_input(item: PluginSkillField) -> rx.Component:
    """Badges with an input after them: Enter adds, x or Backspace removes."""
    def badge(tag: rx.Var, removable: bool) -> rx.Component:
        return rx.badge(
            tag,
            *([rx.icon("x", size=13, cursor="pointer", aria_label="Remove",
                       on_click=AdminState.remove_tag(item.key, tag))]
              if removable else []),
            variant="soft", color_scheme="indigo", size="2", radius="full",
            gap="0.35rem", max_width="100%")
    return rx.cond(
        AdminState.skill_plugin != "",
        rx.flex(rx.foreach(item.tag_values, lambda tag: badge(tag, False)),
                gap="0.4rem", wrap="wrap", width="100%"),
        rx.flex(
            rx.foreach(item.tag_values, lambda tag: badge(tag, True)),
            rx.el.input(
                value=rx.cond(AdminState.tag_draft_key == item.key,
                              AdminState.tag_draft, ""),
                placeholder=item.placeholder,
                on_change=lambda value: AdminState.set_tag_draft(item.key,
                                                                 value),
                on_key_down=lambda pressed: AdminState.tag_key_down(
                    item.key, pressed),
                style={"flex": "1", "min_width": "12rem", "border": "none",
                       "outline": "none", "background": "transparent",
                       "font_size": "0.88rem", "padding": "0.2rem 0"}),
            gap="0.4rem", wrap="wrap", align="center", width="100%",
            min_height="2.4rem", padding="0.35rem 0.6rem", border=BORDER,
            border_radius="4px", background=SURFACE))


def plugin_skill_field(item: PluginSkillField) -> rx.Component:
    def on_change(value):
        return AdminState.set_skill_plugin_field(item.key, value)
    return field(item.label,
                 rx.cond(item.tags, tags_input(item),
                         rx.cond(item.searchable, field_picker(item),
                         rx.cond(item.choices.length() > 0,
                                 choice_select(item.choices, item.value,
                                               on_change),
                                 rx.cond(item.multiline,
                                 rx.text_area(value=item.value,
                                              placeholder=item.placeholder,
                                              on_change=on_change, width="100%",
                                              min_height="6rem"),
                                 rx.input(value=item.value,
                                          placeholder=item.placeholder,
                                          on_change=on_change, width="100%"))))),
                 rx.cond(item.hint != "",
                         rx.text(item.hint, color=MUTED, font_size="0.82rem")))


def markdown_panel(title: str, content: rx.Var, icon: str = "info",
                   open_: bool | rx.Var = True) -> rx.Component:
    """Markdown a plugin supplies, in a panel the reader can collapse.

    A native ``<details>``: its summary is not a form control, so it still
    opens and closes inside the disabled fieldset of a read-only skill.
    """
    return rx.el.details(
        # The browser's own marker sits on the text baseline, never quite level
        # with an icon, so it is hidden (see the app style) and drawn here.
        rx.el.summary(rx.hstack(rx.icon("chevron-right", size=15,
                                        class_name="details-chevron"),
                                rx.icon(icon, size=15),
                                rx.text(title, font_weight="600",
                                        font_size="0.85rem"),
                                spacing="2", align="center"),
                      cursor="pointer", class_name="markdown-panel-summary"),
        rx.box(rx.markdown(content), font_size="0.85rem",
               padding_top="0.5rem"),
        open=open_,
        padding="0.75rem 1rem", background=SURFACE, border=BORDER,
        width="100%")


def trigger_description_panel() -> rx.Component:
    """What the selected plugin trigger passes to the skill."""
    return markdown_panel("What this trigger passes to the skill",
                          AdminState.active_trigger_description,
                          open_=False)


def conflict_callout(message: rx.Var) -> rx.Component:
    return rx.callout(message, icon="triangle-alert", color_scheme="red",
                      size="1", width="100%")


def skill_editor() -> rx.Component:
    read_only = AdminState.skill_plugin != ""
    return rx.vstack(
        rx.hstack(rx.button(rx.icon("arrow-left", size=16), "Back", variant="ghost",
                            on_click=AdminState.close_skill), rx.spacer(),
                  rx.cond(read_only, rx.fragment(), rx.hstack(
                      delete_skill_dialog(),
                      rx.button(rx.icon("save", size=16), "Save skill",
                                on_click=AdminState.save_skill),
                      spacing="3")),
                  spacing="3",
                  width="100%"),
        rx.cond(read_only,
                rx.callout(
                    rx.text("Installed by the ", rx.code(AdminState.skill_plugin),
                            " plugin, so it is read-only here. Change it in the "
                            "plugin, or copy it into a skill of your own."),
                    icon="lock", size="1", width="100%")),
        rx.cond(AdminState.skill_conflict != "",
                conflict_callout(AdminState.skill_conflict)),
        # A disabled fieldset disables every control inside it, the pickers
        # included, which is all a plugin's skill needs to be read-only.
        rx.el.fieldset(rx.vstack(
            rx.grid(
                field("Name", rx.input(value=AdminState.skill_name,
                                       on_change=AdminState.set_skill_name, width="100%")),
                field("Skill type", rx.select(SKILL_TYPES, value=AdminState.skill_type,
                                              on_change=AdminState.set_skill_type, width="100%")),
                columns=rx.breakpoints(initial="1", md="2"), gap="1rem", width="100%"),
            field("Description", rx.text_area(value=AdminState.skill_description,
                                              on_change=AdminState.set_skill_description,
                                              width="100%", min_height="5rem")),
            rx.grid(agent_picker(),
                    # Effort and context window share the model's column; the
                    # model takes all of it when the picked model has neither.
                    rx.flex(rx.box(model_picker(), flex="1", min_width="0"),
                            effort_picker(),
                            context_picker(),
                            direction=rx.breakpoints(
                                initial="column", sm="row"),
                            gap="1rem", align="start", width="100%"),
                    columns=rx.breakpoints(initial="1", md="2"), gap="1rem",
                    align="start", width="100%"),
            rx.cond(AdminState.skill_type == "cron trigger",
                    field("Cron expression", rx.input(value=AdminState.skill_cron,
                                                      on_change=AdminState.set_skill_cron, width="100%"),
                          rx.hstack(rx.icon("clock-3", size=14), rx.text(AdminState.cron_description),
                                    color=MUTED, font_size="0.82rem"))),
            rx.cond(AdminState.skill_type == "email trigger",
                    field("Email address", rx.input(value=AdminState.skill_email,
                                                    on_change=AdminState.set_skill_email, width="100%"))),
            rx.cond(AdminState.skill_type == "aws-sqs trigger",
                    field("AWS SQS queue", rx.input(value=AdminState.skill_sqs,
                                                    on_change=AdminState.set_skill_sqs, width="100%"))),
            rx.cond(AdminState.skill_type == "issue trigger",
                    rx.grid(
                        field("Issue type", rx.select(
                            AdminState.skill_issue_types,
                            value=AdminState.skill_issue_type,
                            on_change=AdminState.set_skill_issue_type, width="100%")),
                        field("Issue statuses", rx.input(value=AdminState.skill_issue_status,
                                                         on_change=AdminState.set_skill_issue_status,
                                                         placeholder="Ready, In progress", width="100%")),
                        columns=rx.breakpoints(initial="1", md="2"), gap="1rem", width="100%")),
            rx.cond(AdminState.active_plugin_fields.length() > 0,
                    rx.vstack(rx.foreach(AdminState.active_plugin_fields,
                                         plugin_skill_field),
                              spacing="4", width="100%")),
            rx.vstack(
                rx.checkbox("Use other fields in frontmatter (for instance allowed-tools)",
                            checked=AdminState.skill_extra_enabled,
                            on_change=AdminState.set_skill_extra_enabled,
                            size="2"),
                rx.cond(
                    AdminState.skill_extra_enabled,
                    field("Other frontmatter fields",
                          rx.text_area(value=AdminState.skill_extra,
                                       on_change=AdminState.set_skill_extra,
                                       placeholder="allowed-tools: Bash",
                                       width="100%", min_height="7rem",
                                       font_family="IBM Plex Mono, monospace"),
                          rx.text("YAML lines written into the frontmatter as they are.",
                                  color=MUTED, font_size="0.82rem"))),
                spacing="3", align="start", width="100%"),
            rx.cond(AdminState.active_trigger_description != "",
                    trigger_description_panel()),
            field("Skill body", rx.text_area(value=AdminState.skill_body, on_change=AdminState.set_skill_body,
                                             width="100%", min_height="25rem",
                                             font_family="IBM Plex Mono, monospace")),
            spacing="5", align="start", width="100%"),
            disabled=read_only,
            border="none", padding="0", margin="0", min_width="0",
            width="100%"),
        rx.cond(AdminState.skill_type == "cron trigger",
                rx.button(rx.icon("play", size=16), "Run on next tick", variant="outline",
                          on_click=AdminState.force_run_skill)),
        spacing="5", align="start", width="100%",
    )


def skills_page() -> rx.Component:
    listing = rx.vstack(
        rx.flex(rx.input(placeholder="New skill name", value=AdminState.new_skill_name,
                         on_change=AdminState.set_new_skill_name, flex="1"),
                rx.button(rx.icon("plus", size=16), "Create",
                          on_click=AdminState.create_skill),
                gap="0.75rem", width="100%"),
        rx.grid(rx.box(
            rx.input(placeholder="Search skills", value=AdminState.skill_query,
                     on_change=AdminState.set_skill_query,
                     padding_right="2.5rem", width="100%"),
            rx.cond(AdminState.skill_query != "",
                    rx.icon_button(rx.icon("x", size=16), variant="ghost", size="1",
                                   aria_label="Clear skills search",
                                   on_click=AdminState.set_skill_query(
                        ""),
                        position="absolute", right="0.5rem", top="50%",
                        transform="translateY(-50%)")),
            position="relative", width="100%"),
            rx.select(["All", *SKILL_TYPES], value=AdminState.skill_filter,
                      on_change=AdminState.set_skill_filter, width="100%"),
            columns=rx.breakpoints(initial="1", md="3fr 1fr"), gap="0.75rem", width="100%"),
        rx.cond(AdminState.agents_card_visible | (AdminState.filtered_skills.length() > 0),
                rx.grid(rx.cond(AdminState.agents_card_visible, agents_card()),
                        rx.foreach(AdminState.filtered_skills, skill_card),
                        columns=rx.breakpoints(initial="1", md="2", xl="3"), gap="1rem", width="100%"),
                empty_state("search-x", "No skills match this view.")),
        spacing="5", align="start", width="100%")
    return shell(rx.vstack(page_header("Skills", "Create and configure agent capabilities."),
                           rx.cond(AdminState.editing_agents, agents_editor(),
                                   rx.cond(AdminState.selected_skill ==
                                           "", listing, skill_editor())),
                           align="start", width="100%"))


def memory_row(entry: MemoryEntry) -> rx.Component:
    return rx.cond(
        entry.matched,
        rx.flex(
            rx.vstack(rx.text(entry.title, font_weight="600"), rx.text(entry.hook, color=MUTED,
                                                                       font_size="0.85rem"),
                      spacing="1", align="start", flex="1"),
            rx.text(entry.file, color=MUTED,
                    font_family="IBM Plex Mono, monospace", font_size="0.8rem"),
            rx.button(rx.icon("pencil", size=15), variant="ghost",
                      on_click=AdminState.edit_memory(entry.file), aria_label="Edit memory"),
            rx.button(rx.icon("trash-2", size=15), variant="ghost", color_scheme="red",
                      on_click=AdminState.delete_memory(entry.file, entry.raw), aria_label="Delete memory"),
            gap="0.75rem", align="center", padding="1rem", background=SURFACE,
            border=BORDER, width="100%"),
        rx.box(rx.text(entry.raw, font_family="IBM Plex Mono, monospace", font_size="0.85rem"),
               padding="1rem", border=BORDER, background=SURFACE),
    )


def memory_editor() -> rx.Component:
    return rx.vstack(
        rx.hstack(rx.button(rx.icon("arrow-left", size=16), "Back", variant="ghost",
                            on_click=AdminState.close_memory),
                  rx.heading(AdminState.selected_memory,
                             size="4"), rx.spacer(),
                  rx.button(rx.icon("save", size=16), "Save memory",
                            on_click=AdminState.save_memory),
                  width="100%"),
        rx.text_area(value=AdminState.memory_content, on_change=AdminState.set_memory_content,
                     width="100%", min_height="32rem", font_family="IBM Plex Mono, monospace"),
        spacing="4", width="100%"),


COPILOT_MEMORY_URL = "https://github.com/settings/copilot/memory"


def copilot_memory_notice() -> rx.Component:
    """Github Copilot keeps memory in the GitHub account, not in the repository."""
    return rx.center(
        rx.vstack(
            rx.icon("notebook-text", size=28, color=SUBTLE_ICON),
            rx.text("Memory is stored in GitHub account and can be managed here",
                    color=MUTED),
            rx.link(COPILOT_MEMORY_URL, href=COPILOT_MEMORY_URL, is_external=True,
                    color=ACCENT),
            spacing="3", align="center"),
        border="1px dashed var(--codee-border)",
        min_height="10rem",
        width="100%",
    )


def memory_page() -> rx.Component:
    listing = rx.cond(AdminState.memories.length() > 0,
                      rx.vstack(rx.foreach(AdminState.memories,
                                memory_row), spacing="3", width="100%"),
                      empty_state("notebook-text", "No memories yet."))
    return shell(rx.vstack(page_header("Memory", "Manage agent provider's memory."),
                           rx.cond(AdminState.coding_agent == "github_copilot",
                                   copilot_memory_notice(),
                                   rx.cond(AdminState.selected_memory ==
                                           "", listing, memory_editor())),
                           align="start", width="100%"))


def repository_row(repository: RepositorySummary) -> rx.Component:
    return rx.flex(
        rx.icon("folder-git-2", size=18, color=SUBTLE_ICON),
        rx.vstack(
            rx.hstack(rx.text(repository.name, font_weight="600"),
                      rx.cond(repository.default_branch != "",
                              rx.badge(rx.icon("house", size=12),
                                       repository.default_branch,
                                       color_scheme="blue", variant="soft",
                                       custom_attrs={"title": "Default branch"})),
                      spacing="2", align="center"),
            rx.cond(repository.url != "",
                    rx.text(repository.url, color=MUTED, font_family=MONO,
                            font_size="0.8rem")),
            spacing="2", align="start", flex="1", min_width="0"),
        gap="0.85rem", align="start", padding="1rem", background=SURFACE,
        border=BORDER, width="100%")


def repositories_page() -> rx.Component:
    listing = rx.cond(
        AdminState.repositories.length() > 0,
        rx.vstack(rx.foreach(AdminState.repositories, repository_row),
                  spacing="3", width="100%"),
        empty_state("folder-git-2", "No repositories cloned yet."))
    return shell(rx.vstack(
        page_header("Repositories",
                    "Repositories the coding agents work in."),
        rx.box(
            rx.flex(
                rx.input(placeholder="git@github.com:org/repo.git",
                         value=AdminState.new_repository_url,
                         on_change=AdminState.set_new_repository_url,
                         flex="1"),
                rx.button(rx.icon("plus", size=16), "Add repository",
                          loading=AdminState.adding_repository,
                          on_click=AdminState.add_repository),
                gap="0.75rem", width="100%"),
            rx.text("Clones a bare repository into repositories/<name>/.bare "
                    "and checks out its default branch as a worktree beside it. "
                    "A first clone can take a few minutes and is given up "
                    "after five.",
                    color=MUTED, font_size="0.82rem", margin_top="0.75rem"),
            padding="1.25rem", background=SURFACE, border=BORDER, width="100%"),
        rx.callout(
            rx.fragment(
                "The agents work better when they know what each repository "
                "is for: describe them in ",
                rx.link(AGENTS_FILE, on_click=AdminState.open_agents_editor,
                        color=ACCENT, cursor="pointer",
                        text_decoration="underline"),
                ".",
            ),
            icon="info", size="1", color_scheme="gray", width="100%"),
        listing,
        spacing="5", align="start", width="100%"))


def highlighted_run_text(text: rx.Var, parts: rx.Var, **props: Any) -> rx.Component:
    """Render match segments as text nodes, never as injected HTML."""
    return rx.cond(
        parts.length() > 0,
        rx.text(rx.foreach(parts, lambda part: rx.cond(
            part.matched,
            rx.el.mark(part.text, background=rx.color_mode_cond("#ffe082", "#705419"),
                       color=rx.color_mode_cond("#593d00", "#fff4b8"),
                       border_radius="2px"),
            rx.el.span(part.text))), **props),
        rx.text(text, **props),
    )


def run_markdown(text: rx.Var, parts: rx.Var) -> rx.Component:
    """A prompt or response rendered as markdown, or as highlighted text while searching.

    Prompts carry issue and email bodies, so raw HTML stays off: a tag in them
    shows as text instead of reaching the page. Math is off too, so dollar
    amounts read as written. A search hit falls back to plain text, because
    the marks can only be drawn over text the page has not parsed.
    """
    return rx.cond(
        parts.length() > 0,
        highlighted_run_text(text, parts, white_space="pre-wrap"),
        rx.box(rx.markdown(text, use_raw=False, use_math=False, use_katex=False),
               width="100%", overflow_x="auto"),
    )


def run_details(run: RunRecord) -> rx.Component:
    """What a run was asked, what it answered, and its logs."""
    return rx.vstack(
        rx.text("User message", font_weight="600"),
        run_markdown(run.user_message, run.user_message_parts),
        rx.cond((run.message != "") & (run.message != run.user_message),
                rx.fragment(
                rx.text("Original message", font_weight="600",
                        margin_top="0.75rem"),
                run_markdown(run.message, run.message_parts))),
        rx.cond(run.response != "", rx.fragment(
            rx.text("LLM response", font_weight="600",
                    margin_top="0.75rem"),
            run_markdown(run.response, run.response_parts))),
        rx.cond(run.debug_logs != "", rx.fragment(
                rx.text("Debug logs", font_weight="600",
                        margin_top="0.75rem"),
                rx.text(run.debug_logs, white_space="pre-wrap",
                        font_family="IBM Plex Mono, monospace",
                        font_size="0.8rem"))),
        spacing="2", align="start", width="100%")


def run_row(run: RunRecord) -> rx.Component:
    return rx.box(
        rx.flex(
            rx.vstack(rx.hstack(rx.text(run.skill_name, font_weight="600"),
                                rx.badge(run.status, color_scheme=rx.cond(
                                    run.status == "succeeded", "green",
                                    rx.cond(run.status == "killed", "gray", "red")))),
                      rx.hstack(
                      rx.text(local_datetime(run.ended_at)),
                      rx.text("(", run.relative_age_label, ")"),
                      color=MUTED, font_size="0.8rem",
                      font_family="IBM Plex Mono, monospace",
                      spacing="2"),
                      rx.text("Duration: ", run.duration_label, color=MUTED,
                              font_size="0.8rem",
                              font_family="IBM Plex Mono, monospace"),
                      rx.text("Thread ID: ", run.session_id, color=MUTED,
                              font_size="0.8rem",
                              font_family="IBM Plex Mono, monospace"),
                      highlighted_run_text(
                          run.preview, run.preview_parts, color=MUTED),
                      rx.cond(run.error != "", rx.text(
                          run.error, color="#b42318", font_size="0.85rem")),
                      history_button(run.history_key, variant="soft",
                                     margin_bottom="0.75rem"),
                      spacing="2", align="start", flex="1"),
            rx.badge(run.trigger_type, variant="outline"),
            rx.cond(run.viewer_url != "", rx.link(rx.icon("external-link", size=16), href=run.viewer_url,
                                                  is_external=True, aria_label="View session", color=ACCENT)),
            gap="1rem", align="start", width="100%"),
        rx.cond((run.user_message != "") | (run.response != "") | (run.debug_logs != ""), rx.accordion.root(rx.accordion.item(
            header="Run info", content=run_details(run), value=run.ended_at),
            collapsible=True, width="100%")),
        padding="1rem", background=SURFACE, border=BORDER, width="100%")


def runs_page() -> rx.Component:
    listing = rx.vstack(
        rx.foreach(AdminState.runs, run_row),
        rx.cond(AdminState.runs_has_more,
                rx.button(rx.cond(AdminState.runs_loading, "Loading...",
                                  f"Load {RUNS_PAGE_SIZE} more"),
                          variant="soft", width="100%",
                          disabled=AdminState.runs_loading,
                          on_click=AdminState.load_more_runs)),
        spacing="3", width="100%")
    return shell(rx.vstack(page_header("Runs", "Recent trigger executions and outcomes."),
                           rx.box(
                               rx.input(placeholder="Search prompts and LLM responses",
                                        value=AdminState.runs_query,
                                        on_change=AdminState.search_runs,
                                        debounce_timeout=300, padding_right="2.5rem",
                                        width="100%"),
                               rx.cond(AdminState.runs_query != "",
                                       rx.icon_button(rx.icon("x", size=16), variant="ghost",
                                                      size="1", aria_label="Clear runs search",
                                                      on_click=AdminState.search_runs(
                                                          ""),
                                                      position="absolute", right="0.5rem",
                                                      top="50%", transform="translateY(-50%)")),
                               position="relative", width="100%"),
                           rx.cond(AdminState.runs.length() > 0, listing,
                                   rx.cond(AdminState.runs_query != "",
                                           empty_state(
                                               "search-x", "No runs match your search."),
                                           empty_state("history", "No runs recorded yet."))),
                           align="start", width="100%"))


def task_history_page() -> rx.Component:
    return shell(rx.fragment(task_history_view(AdminState.open_run),
                             run_detail_dialog()))


def workflow_warning(message: rx.Var) -> rx.Component:
    return rx.callout(
        message,
        icon="triangle-alert",
        color_scheme="orange",
        width="100%",
    )


def edge_menu_item(skill: rx.Var) -> rx.Component:
    return rx.button(
        rx.icon("pencil", size=15),
        rx.text("Edit skill", font_weight="500"),
        rx.text(
            skill,
            color=MUTED,
            font_family="IBM Plex Mono, monospace",
            font_size="0.8rem",
        ),
        variant="ghost",
        justify="start",
        width="100%",
        on_click=AdminState.edit_workflow_skill(skill),
    )


def edge_tooltip_reason(reason: rx.Var) -> rx.Component:
    return rx.text(reason, size="2", color="var(--codee-text)")


def workflow_edge_tooltip() -> rx.Component:
    """Why the hovered transition exists: the skill text it was read from."""
    return rx.cond(
        AdminState.edge_tooltip_reasons.length() > 0,
        rx.vstack(
            rx.text(
                "Transition reason",
                size="1",
                color=MUTED,
                font_weight="600",
                text_transform="uppercase",
                letter_spacing="0.06em",
            ),
            rx.foreach(AdminState.edge_tooltip_reasons, edge_tooltip_reason),
            position="fixed",
            left=AdminState.edge_tooltip_left,
            top=AdminState.edge_tooltip_top,
            z_index="39",
            spacing="1",
            padding="0.5rem 0.65rem",
            max_width="26rem",
            background=SURFACE,
            border=BORDER,
            border_radius="6px",
            box_shadow="0 8px 24px rgba(0, 0, 0, 0.28)",
            # The pointer has to stay on the arrow: a tooltip that catches it
            # would swallow the hover and flicker itself away.
            pointer_events="none",
        ),
    )


def workflow_edge_menu() -> rx.Component:
    """Context menu anchored to the last clicked transition arrow."""
    return rx.cond(
        AdminState.edge_menu_skills.length() > 0,
        rx.fragment(
            rx.box(
                position="fixed",
                inset="0",
                z_index="40",
                on_click=AdminState.close_edge_menu,
            ),
            rx.vstack(
                rx.foreach(AdminState.edge_menu_skills, edge_menu_item),
                position="fixed",
                left=AdminState.edge_menu_left,
                top=AdminState.edge_menu_top,
                z_index="41",
                spacing="1",
                padding="0.3rem",
                min_width="12rem",
                background=SURFACE,
                border=BORDER,
                border_radius="6px",
                box_shadow="0 8px 24px rgba(0, 0, 0, 0.28)",
            ),
        ),
    )


def workflow_section(section: WorkflowSection) -> rx.Component:
    """One work item's graph. Built per section so the page grows with Settings."""
    nodes, edges, warnings = section.nodes, section.edges, section.warnings
    return rx.vstack(
        rx.heading(section.title, size="5"),
        rx.cond(
            nodes.length() > 0,
            rx.vstack(
                rx.cond(
                    warnings.length() > 0,
                    rx.vstack(
                        rx.foreach(warnings, workflow_warning),
                        spacing="3",
                        width="100%",
                    ),
                ),
                workflow_graph(
                    nodes,
                    edges,
                    on_edge_click=AdminState.open_edge_menu,
                    on_edge_mouse_enter=AdminState.show_edge_tooltip,
                    on_edge_mouse_leave=AdminState.hide_edge_tooltip,
                    on_pane_click=AdminState.close_edge_menu,
                ),
                spacing="4",
                width="100%",
            ),
            empty_state(
                "git-branch",
                "No " + section.issue_type + " issue-trigger skills found.",
            ),
        ),
        spacing="4",
        align="start",
        width="100%",
    )


def workflow_progress_line(line: rx.Var[str]) -> rx.Component:
    return rx.text(
        line,
        size="2",
        color_scheme="gray",
        text_align="center",
        white_space="pre-wrap",
        max_width="48rem",
    )


def workflow_running_banner() -> rx.Component:
    """What a run is doing while the graph it will replace is still up.

    Without it a generation started over an existing graph is invisible, and
    the Regenerate button that starts one looks broken.
    """
    return rx.cond(
        AdminState.workflow_running,
        rx.hstack(
            rx.spinner(size="2"),
            rx.vstack(
                rx.text("Generating the workflow...", size="2",
                        font_weight="600"),
                rx.foreach(AdminState.workflow_progress,
                           workflow_running_line),
                spacing="1",
                align="start",
                width="100%",
            ),
            spacing="3",
            align="start",
            width="100%",
            padding="0.75rem",
            border=BORDER,
            border_radius="6px",
            background=SURFACE,
        ),
    )


def workflow_running_line(line: rx.Var[str]) -> rx.Component:
    return rx.text(
        line,
        size="2",
        color_scheme="gray",
        white_space="pre-wrap",
    )


def workflow_page() -> rx.Component:
    return shell(rx.vstack(
        rx.flex(
            rx.box(page_header(
                "Workflow",
                "Status transitions per work item, inferred from issue-trigger skills."),
                flex="1 1 18rem"),
            open_task_form(),
            rx.vstack(
                rx.hstack(
                    model_select(
                        label=AdminState.workflow_model_label,
                        query=AdminState.workflow_model_query,
                        set_query=AdminState.set_workflow_model_query,
                        custom_query=AdminState.custom_workflow_model_query,
                        choose=AdminState.choose_workflow_model,
                        options=AdminState.filtered_workflow_models,
                        loading=AdminState.workflow_models_loading,
                        default_label="Best available",
                        width="15rem"),
                    rx.button(
                        rx.icon("refresh-cw", size=16),
                        "Regenerate",
                        variant="outline",
                        loading=AdminState.workflow_running,
                        on_click=AdminState.load_workflow(True),
                    ),
                    spacing="3",
                    align="center",
                    wrap="wrap",
                ),
                rx.text(AdminState.workflow_model_hint, color=MUTED,
                        font_size="0.82rem", max_width="24rem"),
                spacing="2",
                align="start",
                max_width="100%",
            ),
            align="start",
            justify=rx.breakpoints(initial="start", md="end"),
            wrap="wrap",
            gap="1rem",
            width="100%",
        ),
        rx.cond(
            AdminState.workflow_loading,
            rx.center(
                rx.vstack(
                    rx.spinner(size="3"),
                    rx.foreach(AdminState.workflow_progress,
                               workflow_progress_line),
                    spacing="3",
                    align="center",
                    width="100%",
                ),
                min_height="48rem",
                width="100%",
            ),
            rx.cond(
                AdminState.workflow_error != "",
                rx.callout(
                    AdminState.workflow_error,
                    icon="triangle-alert",
                    color_scheme="red",
                    width="100%",
                ),
                rx.vstack(
                    workflow_running_banner(),
                    rx.foreach(AdminState.workflow_sections, workflow_section),
                    spacing="8",
                    width="100%",
                ),
            ),
        ),
        workflow_edge_menu(),
        workflow_edge_tooltip(),
        align="start",
        width="100%",
    ))


def sessions_page() -> rx.Component:
    return shell(rx.vstack(
        page_header(
            "Sessions", "Open the configured coding agent session viewer."),
        rx.cond(AdminState.session_viewer != "",
                rx.link(rx.button(rx.icon("external-link", size=16), "Open session viewer"),
                        href=AdminState.session_viewer, is_external=True),
                empty_state("key-round", "Set CODEE_SESSION_VIEWER_URL to enable the session viewer.")),
        align="start", width="100%"))


def azure_step(number: int, title: str, detail: rx.Component | str) -> rx.Component:
    return rx.hstack(
        rx.box(str(number), color="white", background=ACCENT_DEEP, min_width="1.4rem",
               height="1.4rem", display="grid", place_items="center",
               border_radius="50%", font_size="0.75rem", font_weight="700"),
        rx.vstack(rx.text(title, font_weight="600", font_size="0.9rem"),
                  rx.text(detail, color=MUTED, font_size="0.85rem")
                  if isinstance(detail, str) else detail,
                  spacing="1", align="start", width="100%"),
        spacing="3", align="start", width="100%")


def azure_redirect_uri_box() -> rx.Component:
    """The redirect URI to register, copyable — Entra ID matches it character for character."""
    return rx.hstack(
        rx.input(value=AdminState.azure_redirect_uri, read_only=True,
                 font_family="IBM Plex Mono, monospace", font_size="0.8rem",
                 width="100%"),
        rx.button(rx.icon("copy", size=15), variant="outline", type="button",
                  on_click=rx.set_clipboard(AdminState.azure_redirect_uri)),
        spacing="2", width="100%")


def azure_instructions() -> rx.Component:
    """Collapsed by default: needed once, when the Entra app is first created."""
    return rx.accordion.root(
        rx.accordion.item(
            header=rx.text("How to create the Azure app registration",
                           font_size="0.9rem", font_weight="600"),
            content=rx.vstack(
                azure_step(1, "Register the app",
                           "Azure portal → Microsoft Entra ID → App registrations → "
                           "New registration. Name it Codee. Use the directory that "
                           "backs your Azure DevOps organization."),
                azure_step(2, "Add a Web redirect URI",
                           rx.vstack(
                               rx.text("Platform Web — not SPA, because Codee exchanges the "
                                       "code on the server with the client secret.",
                                       color=MUTED, font_size="0.85rem"),
                               azure_redirect_uri_box(),
                               spacing="2", width="100%")),
                azure_step(3, "Grant the Azure DevOps permission",
                           "API permissions → Add a permission → Azure DevOps → Delegated "
                           "→ user_impersonation → Add. Entra publishes no read-only scope "
                           "for Azure DevOps; Codee only ever issues read calls, and you can "
                           "narrow it further by connecting with an account that has Readers "
                           "access to only the projects it should see."),
                azure_step(4, "Create a client secret",
                           "Certificates & secrets → New client secret. Copy the Value "
                           "column immediately — Azure hides it once you leave the page."),
                azure_step(5, "Copy the app identifiers",
                           "From Overview: Application (client) ID and Directory (tenant) ID."),
                azure_step(6, "Fill the fields below and connect",
                           "Connecting sends you to Microsoft to sign in. Codee stores the "
                           "resulting access and refresh tokens and renews them on its own."),
                spacing="4", padding="1rem 0.25rem", width="100%"),
        ),
        type="single", collapsible=True, variant="ghost", width="100%")


def azure_connection_status() -> rx.Component:
    return rx.cond(
        AdminState.azure_connected,
        rx.hstack(
            rx.icon("circle-check", size=17, color=ACCENT),
            rx.vstack(
                rx.text(rx.cond(AdminState.azure_account != "",
                                f"Connected as {AdminState.azure_account}",
                                "Connected to Azure DevOps"),
                        font_weight="600", font_size="0.9rem"),
                rx.text(AdminState.azure_expires_label,
                        color=MUTED, font_size="0.8rem"),
                spacing="1", align="start"),
            rx.spacer(),
            rx.button("Disconnect", variant="outline", color_scheme="red",
                      type="button", on_click=AdminState.disconnect_azure_devops),
            align="center", width="100%"),
        rx.callout("Not connected. Fill in the app details, then connect.",
                   icon="info", size="1", color_scheme="gray", width="100%"),
    )


def azure_fields() -> rx.Component:
    return rx.vstack(
        azure_instructions(),
        field("Organization URL", rx.input(value=AdminState.azure_organization_url,
                                           on_change=AdminState.set_azure_organization_url,
                                           placeholder="https://dev.azure.com/your-org",
                                           width="100%"),
              hint=rx.text("Work items are picked up from every project in this "
                           "organization the connected account can read.",
                           color=MUTED, font_size="0.8rem")),
        field("Application (client) ID", rx.input(value=AdminState.azure_client_id,
                                                  on_change=AdminState.set_azure_client_id,
                                                  width="100%")),
        field("Client secret", rx.input(value=AdminState.azure_client_secret,
                                        on_change=AdminState.set_azure_client_secret,
                                        type="password", width="100%")),
        field("Directory (tenant) ID", rx.input(value=AdminState.azure_tenant_id,
                                                on_change=AdminState.set_azure_tenant_id,
                                                width="100%"),
              hint=rx.text("Optional. Leave empty to sign in against any work or school "
                           "directory you belong to.", color=MUTED, font_size="0.8rem")),
        azure_connection_status(),
        rx.button(rx.icon("plug", size=16),
                  rx.cond(AdminState.azure_connected,
                          "Reconnect to Azure DevOps", "Connect to Azure DevOps"),
                  type="button", disabled=~AdminState.azure_can_connect,
                  on_click=AdminState.connect_azure_devops),
        spacing="4", width="100%")


def mcp_setup_button() -> rx.Component:
    """The setup button, built fresh per branch so each can sit in its own row."""
    return rx.button(
        rx.icon("file-cog", size=16), AdminState.mcp_button_label,
        type="button", variant="outline",
        disabled=~AdminState.mcp_can_setup,
        on_click=AdminState.setup_tasks_mcp)


def tasks_mcp_setup() -> rx.Component:
    """Hand the provider's credentials to the coding agent as an MCP server."""
    return rx.vstack(
        rx.cond(
            AdminState.mcp_configured,
            # Already installed: the state is the sentence, and the button that
            # rewrites it with whatever the fields now say sits beside it.
            rx.hstack(
                rx.icon("circle-check", size=16, color="var(--green-9)"),
                rx.text("MCP config already set up.", font_size="0.85rem"),
                mcp_setup_button(),
                spacing="3", align="center", width="100%"),
            rx.hstack(
                mcp_setup_button(),
                rx.cond(
                    AdminState.mcp_can_setup,
                    rx.text("Writes .mcp.json so the coding agent can read and "
                            "update tasks itself.",
                            color=MUTED, font_size="0.8rem"),
                    rx.text(AdminState.mcp_missing_hint,
                            color=MUTED, font_size="0.8rem")),
                spacing="3", align="center", width="100%")),
        rx.cond(
            AdminState.mcp_setup_message != "",
            rx.cond(
                AdminState.mcp_setup_ok,
                rx.callout(AdminState.mcp_setup_message, icon="circle-check",
                           size="1", color_scheme="green", width="100%"),
                rx.callout(AdminState.mcp_setup_message, icon="circle-alert",
                           size="1", color_scheme="red", width="100%")),
        ),
        spacing="3", width="100%")


def work_item_type_chip(index: Any, provider_type: Any) -> rx.Component:
    """One backend type a work item is polled as, with the way to drop it.

    A chip rather than another dropdown: the types on a row are a set, and a
    row of selects would ask the user to read four boxes to learn what a
    dropdown-less list says at a glance.
    """
    return rx.badge(
        provider_type,
        # A real button rather than an icon with a click handler: unmapping a
        # type is the only way back out of a pick, and a bare svg would put it
        # out of reach of the keyboard and unannounced to a screen reader.
        rx.el.button(
            rx.icon("x", size=12),
            type="button",
            aria_label="Remove work item type " + provider_type,
            title="Remove work item type",
            on_click=lambda: AdminState.remove_work_item_type(
                index, provider_type),
            style={"display": "flex", "alignItems": "center",
                   "cursor": "pointer", "background": "none",
                   "border": "none", "padding": "0", "color": "inherit"}),
        color_scheme="gray", variant="soft", size="2", flex_shrink="0")


def work_item_row(item: WorkItem, index: int) -> rx.Component:
    """One mapping: the Codee work item, and what the provider calls it.

    A work item is found one of two ways, and the control on the left of the
    second cell picks which. Pointed at backend types, each shows as a chip and
    the dropdown beside them adds one more. Given a query instead, the chips
    give way to the box it is written in. The mandatory two
    render with their name read-only and no remove button — the same row as the
    rest, minus the two things that would break the executor. Everything else
    is the user's to name, repoint, and delete.
    """
    # Each side gets its own flex box rather than a bare `width="100%"` child:
    # two flex items both asking for the full row collapse unpredictably, and
    # the name input lost every pixel of it.
    cell = {"flex": "1", "min_width": "0"}
    return rx.hstack(
        rx.box(
            rx.cond(
                item.fixed,
                # Read-only rather than disabled: a disabled input greys its
                # text, and "story" then reads as a placeholder for a name the
                # user still has to type instead of the name it already has.
                rx.input(value=item.name, read_only=True, width="100%",
                         cursor="default"),
                rx.input(value=item.name, placeholder="bug",
                         on_change=lambda value: AdminState.set_work_item_name(
                             index, value),
                         width="100%"),
            ),
            **cell),
        rx.icon("arrow-right", size=16, color=MUTED, flex_shrink="0"),
        rx.box(
            rx.hstack(
                rx.segmented_control.root(
                    rx.segmented_control.item("Types", value="types"),
                    rx.segmented_control.item(
                        AdminState.work_item_query_label, value="query"),
                    value=item.mode, size="1", flex_shrink="0",
                    on_change=lambda value: AdminState.set_work_item_mode(
                        index, value),
                ),
                rx.cond(
                    item.mode == "query",
                    # Nothing here is validated: only the backend can say
                    # whether a condition parses, and Verify connection below
                    # is how it gets asked.
                    rx.input(
                        value=item.query,
                        placeholder=AdminState.work_item_query_placeholder,
                        on_change=lambda value:
                            AdminState.set_work_item_query(index, value),
                        flex="1", min_width="0"),
                    rx.hstack(
                        rx.foreach(
                            item.provider_types,
                            lambda provider_type: work_item_type_chip(
                                index, provider_type)),
                        rx.select(
                            AdminState.work_item_type_options,
                            # Bound to nothing on purpose: picking is what adds
                            # a chip, and the box goes straight back to its
                            # placeholder so the next type can be added without
                            # clearing the last one.
                            value="",
                            placeholder=rx.cond(item.provider_types,
                                                "Add a work item type",
                                                "Select a work item type"),
                            # Inert while the fetch is in flight: the list it
                            # would offer is the thing being replaced, so a
                            # pick made now is a pick from a menu that is about
                            # to change under it.
                            disabled=AdminState.work_item_types_loading,
                            on_change=lambda value:
                                AdminState.add_work_item_type(index, value),
                        ),
                        spacing="2", align="center", wrap="wrap",
                        flex="1", min_width="0"),
                ),
                spacing="2", align="center", width="100%"),
            flex="2", min_width="0"),
        # The delete column is a fixed-width box holding the button rather
        # than the button itself. A ghost button carries a negative margin to
        # align optically, which swallows the row's gap and makes the column
        # 10px narrower than the spacer a fixed row gets — enough for the two
        # flex cells to absorb the difference and leave the rows unaligned.
        rx.box(
            rx.cond(
                item.fixed,
                rx.fragment(),
                # Icon-only, so it needs a name of its own: without one a
                # screen reader announces identical "button"s down the column.
                rx.button(rx.icon("trash-2", size=14), type="button",
                          variant="ghost", color_scheme="red",
                          aria_label="Remove work item " + item.name,
                          title="Remove work item",
                          on_click=lambda: AdminState.remove_work_item(index)),
            ),
            width="2rem", flex_shrink="0", display="flex",
            align_items="center", justify_content="center"),
        spacing="2", align="center", width="100%")


def work_items_setting() -> rx.Component:
    """Which work items Codee picks up, and what each is called in the backend.

    The names on the left are what a skill declares in ``x-codee-issue-type``;
    the types on the right are what the provider offers. Those are fetched when
    the page loads, so the dropdowns are already populated by the time anyone
    opens one. The button is for the case the page load cannot cover: the
    credentials were edited since, and the list belongs to the old ones.
    """
    return rx.vstack(
        rx.hstack(
            rx.text("Work items", weight="medium", font_size="0.85rem"),
            # The fetch can take seconds — Azure DevOps walks the whole
            # organization — so the heading says what is happening rather than
            # leaving the dropdowns looking merely unresponsive.
            rx.cond(
                AdminState.work_item_types_loading,
                rx.hstack(
                    rx.spinner(size="1"),
                    rx.text(f"Loading work item types from "
                            f"{AdminState.mcp_provider_label}…",
                            color=MUTED, font_size="0.8rem"),
                    spacing="2", align="center")),
            spacing="2", align="center", width="100%"),
        rx.foreach(AdminState.work_items, work_item_row),
        rx.hstack(
            rx.button(rx.icon("plus", size=16), "Add work item",
                      type="button", variant="outline",
                      disabled=AdminState.work_item_types_loading,
                      on_click=AdminState.add_work_item),
            rx.button(
                rx.cond(AdminState.work_item_types_loading,
                        rx.spinner(size="2"), rx.icon("refresh-cw", size=16)),
                rx.cond(AdminState.work_item_types_loading,
                        "Loading types…", "Reload types"),
                type="button", variant="outline",
                disabled=(AdminState.work_item_types_loading
                          | ~AdminState.work_item_types_can_load),
                on_click=AdminState.load_work_item_types),
            rx.text(AdminState.work_item_types_hint,
                    color=MUTED, font_size="0.8rem"),
            spacing="3", align="center", width="100%"),
        rx.cond(
            AdminState.work_item_types_error != "",
            rx.callout(AdminState.work_item_types_error, icon="circle-alert",
                       size="1", color_scheme="red", width="100%"),
        ),
        spacing="3", width="100%")


def task_filter_setting() -> rx.Component:
    """One more condition every poll is narrowed by, in the provider's own language.

    Sits under the work items because it answers the same question they do —
    what Codee picks up — and is empty out of the box, which is what keeps the
    query unchanged for everyone who never opens this. Nothing here is
    validated: the backend is the only thing that can say whether a clause
    parses, and **Verify connection** below is how it gets asked.
    """
    return field(
        AdminState.task_filter_label,
        rx.cond(
            AdminState.tasks_provider == "jira",
            rx.text_area(value=AdminState.jira_task_filter,
                         on_change=AdminState.set_jira_task_filter,
                         placeholder='labels = "codee" AND '
                                     'component != "legacy"',
                         rows="2", width="100%"),
            rx.text_area(value=AdminState.azure_task_filter,
                         on_change=AdminState.set_azure_task_filter,
                         placeholder="[System.Tags] CONTAINS 'codee'",
                         rows="2", width="100%")),
        hint=rx.text("Optional. Added to every task query as one more AND "
                     "condition, on top of the work items above.",
                     color=MUTED, font_size="0.8rem"))


def tasks_check_row(check: CheckResult) -> rx.Component:
    """One check: where it stands as an icon, its name, and what it found."""
    marker = {"flex_shrink": "0", "margin_top": "0.15rem"}
    return rx.hstack(
        rx.match(
            check.status,
            ("running", rx.spinner(size="2", **marker)),
            ("ok", rx.icon("circle-check", size=16,
                           color="var(--green-9)", **marker)),
            ("failed", rx.icon("circle-alert", size=16,
                               color="var(--red-9)", **marker)),
            # Still queued: named so the list is complete from the first frame,
            # but visibly not its turn yet.
            rx.icon("circle-dashed", size=16, color=MUTED, **marker)),
        rx.vstack(
            rx.text(check.name, font_size="0.85rem", weight="medium",
                    color=rx.cond(check.status == "waiting", MUTED, TEXT)),
            rx.cond(
                check.message != "",
                rx.text(check.message, color=MUTED, font_size="0.8rem",
                        white_space="pre-wrap", overflow_wrap="anywhere")),
            spacing="1", align="start", width="100%"),
        spacing="2", align="start", width="100%")


def tasks_verification() -> rx.Component:
    """Run the provider checks and print what each one found."""
    return rx.vstack(
        rx.hstack(
            rx.button(
                rx.cond(AdminState.tasks_verifying,
                        rx.spinner(size="2"), rx.icon("plug-zap", size=16)),
                rx.cond(AdminState.tasks_verifying,
                        "Verifying…", "Verify connection"),
                type="button", variant="outline",
                disabled=AdminState.tasks_verifying | ~AdminState.tasks_can_verify,
                on_click=AdminState.verify_tasks_connection),
            rx.cond(
                AdminState.tasks_can_verify,
                # Worth saying up front: the second check spends a coding-agent
                # run and leaves a closed task behind in the real backend.
                rx.text("Pull/modification tasks check.",
                        color=MUTED, font_size="0.8rem"),
                rx.text("Fill in every field above to check the connection.",
                        color=MUTED, font_size="0.8rem")),
            spacing="3", align="center", width="100%"),
        rx.cond(
            AdminState.tasks_checks,
            rx.vstack(rx.foreach(AdminState.tasks_checks, tasks_check_row),
                      spacing="3", width="100%",
                      padding="0.85rem", border=BORDER,
                      background=PAGE_BACKGROUND),
        ),
        spacing="3", width="100%")


def claude_account_row(account: ClaudeAccount) -> rx.Component:
    return account_row(account, AdminState.disconnect_claude_code_account)


def codex_account_row(account: ClaudeAccount) -> rx.Component:
    return account_row(account, AdminState.disconnect_codex_account)


def account_row(account: ClaudeAccount, disconnect: Any) -> rx.Component:
    """One connected account: who it is, whether it is live, and disconnect."""
    return rx.hstack(
        rx.icon("circle-user-round", size=16, color=MUTED, flex_shrink="0"),
        rx.text(rx.cond(account.label != "", account.label,
                        "Account " + account.id.to_string()),
                font_size="0.85rem", overflow="hidden",
                text_overflow="ellipsis", white_space="nowrap"),
        rx.cond(account.subscription != "",
                rx.badge(account.subscription, color_scheme="gray",
                         variant="soft", flex_shrink="0"),
                rx.fragment()),
        rx.cond(account.in_use,
                rx.badge("in use", color_scheme="green", variant="soft",
                         flex_shrink="0"),
                rx.fragment()),
        # Said out loud rather than left to a silent skip: an account that can
        # no longer renew itself is one the user has to sign in again, and
        # nothing else on this page would ever tell them.
        rx.cond(account.needs_reconnect,
                rx.badge("sign in again", color_scheme="amber",
                         variant="soft", flex_shrink="0",
                         title="This account's session has expired. "
                               "Disconnect it and connect it again."),
                rx.fragment()),
        rx.spacer(),
        # Icon-only, so it needs a name of its own: without one a screen reader
        # announces identical "button"s down the column.
        rx.button(rx.icon("trash-2", size=14), type="button",
                  variant="ghost", color_scheme="red",
                  aria_label="Disconnect " + account.label,
                  title="Disconnect this account",
                  on_click=lambda: disconnect(account.id)),
        spacing="3", align="center", width="100%",
        padding="0.45rem 0.7rem", border=BORDER, background=PAGE_BACKGROUND)


def claude_code_sign_in() -> rx.Component:
    """The box that appears while a sign-in is waiting for its code.

    Anthropic prints the code on its own page rather than redirecting anywhere
    Codee could listen, so the last step is a copy and paste. The URL is shown
    as well as opened: the machine running Codee is often a server with no
    browser, and the page has to be openable from wherever the user is.
    """
    return rx.vstack(
        rx.text("Approve the sign-in in the page that opened, then paste the "
                "code it shows back here.", font_size="0.82rem"),
        rx.text("If nothing opened, copy this link into a browser:",
                color=MUTED, font_size="0.8rem"),
        rx.code(AdminState.claude_code_authorize_url, font_size="0.72rem",
                color_scheme="gray", style={"word_break": "break-all"},
                width="100%"),
        rx.hstack(
            rx.input(value=AdminState.claude_code_auth_code,
                     on_change=AdminState.set_claude_code_auth_code,
                     placeholder="Paste the code from that page",
                     type="password", flex="1", min_width="0"),
            rx.button(
                rx.cond(AdminState.claude_code_connecting,
                        rx.spinner(size="2"), rx.icon("check", size=16)),
                rx.cond(AdminState.claude_code_connecting,
                        "Connecting\u2026", "Connect"),
                type="button", disabled=AdminState.claude_code_connecting,
                on_click=AdminState.finish_claude_code_sign_in),
            rx.button("Cancel", type="button", variant="soft",
                      disabled=AdminState.claude_code_connecting,
                      on_click=AdminState.cancel_claude_code_sign_in),
            spacing="3", align="center", width="100%"),
        spacing="3", width="100%", padding="0.85rem",
        border=BORDER, background=PAGE_BACKGROUND)


def claude_code_accounts_setting() -> rx.Component:
    """The connected accounts, and the button that connects another.

    Only drawn while the option is on: with it off Codee never touches the
    credentials file, and a list of accounts under a switched-off setting reads
    as something that is in use.
    """
    return rx.vstack(
        rx.cond(
            AdminState.claude_code_accounts,
            rx.vstack(rx.foreach(AdminState.claude_code_accounts,
                                 claude_account_row),
                      spacing="2", width="100%"),
            rx.callout("Connect at least one account, or Codee will leave "
                       "Claude Code signed in as it already is.",
                       icon="circle-alert", size="1", color_scheme="amber",
                       width="100%")),
        rx.cond(
            AdminState.claude_code_authorize_url != "",
            claude_code_sign_in(),
            rx.button(rx.icon("plus", size=16), "Connect a Claude account",
                      type="button", variant="outline",
                      on_click=AdminState.start_claude_code_sign_in)),
        spacing="3", width="100%")


def claude_code_setting() -> rx.Component:
    """Rotating Claude Code between subscriptions as each one runs out.

    Only on the page when the CLI is installed: the accounts are written into
    Claude Code's own credentials file, so on a machine running Copilot or
    Codex alone this would configure something that can never happen.
    """
    return rx.box(
        rx.heading("Claude Code", size="4", margin_bottom="1rem"),
        rx.vstack(
            rx.checkbox("Use specified accounts - Auto accounts rotate",
                        checked=AdminState.claude_code_rotate_keys,
                        on_change=AdminState.set_claude_code_rotate_keys,
                        size="2"),
            rx.cond(AdminState.claude_code_rotate_keys,
                    claude_code_accounts_setting(), rx.fragment()),
            spacing="3", align="start", width="100%"),
        padding="1.25rem", background=SURFACE, border=BORDER, width="100%")


def codex_sign_in() -> rx.Component:
    """The box shown while a ChatGPT sign-in waits for the pasted address.

    OpenAI sends the browser back to localhost:1455, where ``codex login``
    listens. Codee does not, so that page does not load — its address holds
    the code, and the user pastes it here.
    """
    return rx.vstack(
        rx.text("Sign in with the ChatGPT account in the page that opened. "
                "At the end the browser shows a \"page not found\" error for "
                "localhost:1455. This is expected: copy the full address from "
                "the address bar and paste it here.", font_size="0.82rem"),
        rx.text("If nothing opened, copy this link into a browser:",
                color=MUTED, font_size="0.8rem"),
        rx.code(AdminState.codex_authorize_url, font_size="0.72rem",
                color_scheme="gray", style={"word_break": "break-all"},
                width="100%"),
        rx.hstack(
            rx.input(value=AdminState.codex_auth_code,
                     on_change=AdminState.set_codex_auth_code,
                     placeholder="http://localhost:1455/auth/callback?code=…",
                     type="password", flex="1", min_width="0"),
            rx.button(
                rx.cond(AdminState.codex_connecting,
                        rx.spinner(size="2"), rx.icon("check", size=16)),
                rx.cond(AdminState.codex_connecting,
                        "Connecting\u2026", "Connect"),
                type="button", disabled=AdminState.codex_connecting,
                on_click=AdminState.finish_codex_sign_in),
            rx.button("Cancel", type="button", variant="soft",
                      disabled=AdminState.codex_connecting,
                      on_click=AdminState.cancel_codex_sign_in),
            spacing="3", align="center", width="100%"),
        spacing="3", width="100%", padding="0.85rem",
        border=BORDER, background=PAGE_BACKGROUND)


def codex_setting() -> rx.Component:
    """Rotating Codex between ChatGPT accounts. Only when the CLI is installed."""
    return rx.box(
        rx.heading("Codex", size="4", margin_bottom="1rem"),
        rx.vstack(
            rx.checkbox("Codex: use specified accounts - auto rotate",
                        checked=AdminState.codex_rotate_accounts,
                        on_change=AdminState.set_codex_rotate_accounts,
                        size="2"),
            rx.cond(
                AdminState.codex_rotate_accounts,
                rx.vstack(
                    rx.cond(
                        AdminState.codex_accounts,
                        rx.vstack(rx.foreach(AdminState.codex_accounts,
                                             codex_account_row),
                                  spacing="2", width="100%"),
                        rx.callout("Connect at least one account, or Codee "
                                   "will leave Codex signed in as it already "
                                   "is.", icon="circle-alert", size="1",
                                   color_scheme="amber", width="100%")),
                    rx.cond(
                        AdminState.codex_authorize_url != "",
                        codex_sign_in(),
                        rx.button(rx.icon("plus", size=16),
                                  "Connect a ChatGPT account", type="button",
                                  variant="outline",
                                  on_click=AdminState.start_codex_sign_in)),
                    spacing="3", width="100%"),
                rx.fragment()),
            spacing="3", align="start", width="100%"),
        padding="1.25rem", background=SURFACE, border=BORDER, width="100%")


def github_copilot_setting() -> rx.Component:
    """Settings used only by GitHub Copilot CLI runs."""
    return rx.vstack(
        rx.text("GitHub Copilot", font_size="0.9rem", font_weight="600"),
        field(
            "Prompt prefix",
            rx.text_area(
                value=AdminState.github_copilot_prompt_prefix,
                on_change=AdminState.set_github_copilot_prompt_prefix,
                placeholder="Instructions added before every Copilot prompt",
                width="100%",
                min_height="7rem",
            ),
            rx.text(
                "Added to the beginning of every prompt sent to GitHub Copilot.",
                color=MUTED,
                font_size="0.82rem",
            ),
        ),
        spacing="3", width="100%")


def coding_agent_advanced() -> rx.Component:
    """Collapsed by default: agent-specific tweaks most setups never touch."""
    return rx.accordion.root(
        rx.accordion.item(
            header=rx.text("Advanced", font_size="0.9rem", font_weight="600"),
            content=rx.box(github_copilot_setting(), padding="1rem 0.25rem",
                           width="100%"),
        ),
        type="single", collapsible=True, variant="ghost", width="100%")


def conversation_message(message: ConversationMessage) -> rx.Component:
    is_user = message.role == "user"
    return rx.box(
        rx.text(message.content, white_space="pre-wrap"),
        align_self=rx.cond(is_user, "end", "start"),
        background=rx.cond(is_user, ACTIVE, SURFACE),
        border=rx.cond(is_user, "none", BORDER),
        border_radius="6px",
        padding="0.65rem 0.8rem",
        max_width="85%",
    )


def agent_test_dialog() -> rx.Component:
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title("Test conversation"),
            rx.dialog.description(
                "Chat with the selected coding agent in the Codee project.",
                color=MUTED),
            field(
                "Model",
                model_select(
                    label=AdminState.agent_test_model_label,
                    query=AdminState.agent_test_model_query,
                    set_query=AdminState.set_agent_test_model_query,
                    custom_query=AdminState.custom_agent_test_model_query,
                    choose=AdminState.choose_agent_test_model,
                    options=AdminState.filtered_agent_test_models,
                    loading=AdminState.agent_test_models_loading),
                rx.text(
                    rx.cond(
                        AdminState.agent_test_model == "",
                        "Runs on whatever that agent defaults to.",
                        rx.fragment("Uses ",
                                    rx.code(AdminState.agent_test_model),
                                    " for this conversation.")),
                    color=MUTED, font_size="0.82rem")),
            rx.scroll_area(
                rx.vstack(
                    rx.cond(
                        AdminState.agent_test_messages.length() == 0,
                        rx.text("Send a message to start the conversation.",
                                color=MUTED, font_size="0.9rem",
                                align_self="center", margin_top="3rem"),
                        rx.foreach(AdminState.agent_test_messages,
                                   conversation_message)),
                    width="100%", spacing="3"),
                type="auto", scrollbars="vertical", height="22rem",
                width="100%", margin_top="1rem"),
            rx.form(
                rx.hstack(
                    rx.input(
                        value=AdminState.agent_test_input,
                        on_change=AdminState.set_agent_test_input,
                        placeholder="Message the agent",
                        disabled=AdminState.agent_test_sending,
                        auto_focus=True,
                        width="100%"),
                    rx.button(rx.icon("send", size=16), type="submit",
                              loading=AdminState.agent_test_sending,
                              disabled=AdminState.agent_test_input == ""),
                    spacing="2", width="100%"),
                on_submit=AdminState.send_agent_test_message,
                reset_on_submit=False,
                width="100%", margin_top="1rem"),
            rx.flex(
                rx.dialog.close(rx.button("Close", variant="soft",
                                          color_scheme="gray")),
                justify="end", margin_top="1rem"),
            max_width="38rem"),
        open=AdminState.agent_test_open,
        on_open_change=AdminState.set_agent_test_open,
    )


def plugin_setting_field(plugin: str, item: PluginSettingField) -> rx.Component:
    def on_change(value):
        return AdminState.set_plugin_setting(plugin, item.key, value)
    return rx.cond(item.visible, field(
        item.label,
        rx.cond(item.choices.length() > 0,
                choice_select(item.choices, item.value, on_change),
                rx.cond(item.multiline,
                        rx.text_area(value=item.value,
                                     placeholder=item.placeholder,
                                     on_change=on_change, width="100%",
                                     min_height="5rem"),
                        rx.input(value=item.value, placeholder=item.placeholder,
                                 type=rx.cond(item.secret, "password", "text"),
                                 on_change=on_change, width="100%"))),
        rx.cond(item.hint != "",
                rx.text(item.hint, color=MUTED, font_size="0.82rem"))))


def plugin_detail(label: str, value: rx.Var) -> rx.Component:
    return rx.cond(value != "",
                   rx.hstack(rx.text(label, color=MUTED, font_size="0.82rem",
                                     min_width="4.5rem"),
                             rx.text(value, font_size="0.82rem"),
                             spacing="2", align="start"))


def plugin_sign_in(section: PluginSection) -> rx.Component:
    return rx.vstack(
        rx.hstack(
            rx.cond(section.signed_in_as != "",
                    rx.hstack(rx.icon("circle-check", size=16, color="var(--green-9)"),
                              rx.text("Signed in as ", rx.text.strong(section.signed_in_as),
                                      font_size="0.85rem"),
                              spacing="2", align="center"),
                    rx.hstack(rx.icon("circle-alert", size=16, color=SUBTLE_ICON),
                              rx.text("Not signed in", font_size="0.85rem",
                                      color=MUTED),
                              spacing="2", align="center")),
            rx.spacer(),
            rx.cond(section.signed_in_as != "",
                    rx.button(rx.icon("log-out", size=15), "Sign out",
                              variant="soft", color_scheme="gray",
                              on_click=AdminState.sign_out_plugin(section.name)),
                    rx.button(rx.icon("log-in", size=15), "Sign in",
                              on_click=AdminState.start_plugin_sign_in(section.name))),
            align="center", width="100%"),
        field("Redirect URI",
              rx.input(value=section.redirect_uri,
                       read_only=True, width="100%"),
              rx.text("Register this as a Web redirect URI on the app you sign in with.",
                      color=MUTED, font_size="0.82rem")),
        spacing="3", width="100%", padding_top="0.75rem", border_top=BORDER)


def plugin_actions(section: PluginSection) -> rx.Component:
    """The plugin's own buttons, and what the last one pressed came back with."""
    return rx.vstack(
        rx.flex(
            rx.foreach(section.actions, lambda action: rx.button(
                rx.icon("flask-conical", size=15), action.label,
                variant="outline",
                loading=AdminState.plugin_action_running
                == section.name + ":" + action.value,
                on_click=AdminState.start_plugin_action(section.name,
                                                        action.value))),
            gap="0.75rem", wrap="wrap"),
        rx.cond(
            AdminState.plugin_action_plugin == section.name,
            rx.cond(AdminState.plugin_action_ok,
                    rx.callout(AdminState.plugin_action_message,
                               icon="circle-check", color_scheme="green",
                               size="1", width="100%", white_space="pre-wrap"),
                    rx.callout(AdminState.plugin_action_message,
                               icon="circle-alert", color_scheme="red",
                               size="1", width="100%",
                               white_space="pre-wrap"))),
        spacing="3", width="100%")


def plugin_card(section: PluginSection) -> rx.Component:
    return rx.vstack(
        rx.hstack(
            rx.icon("plug", size=18, color=SUBTLE_ICON),
            rx.heading(section.label, size="4"),
            rx.code(section.name, font_size="0.75rem", color_scheme="gray"),
            rx.spacer(),
            rx.cond(section.log_label != "",
                    rx.button(rx.icon("scroll-text", size=15),
                              # Only the icon fits on a phone.
                              rx.el.span(section.log_label,
                                         display=rx.breakpoints(
                                             initial="none", xs="inline")),
                              aria_label=section.log_label,
                              title=section.log_label, variant="soft",
                              color_scheme="gray", size="1",
                              margin_right="0.75rem",
                              on_click=AdminState.open_plugin_log(
                                  section.name, section.log_label))),
            rx.cond(section.enabled & (section.download_label != ""),
                    # Not a link: Reflex would open its URL as a page of this app.
                    rx.button(rx.icon("download", size=15),
                              # Only the icon fits on a phone.
                              rx.el.span(section.download_label,
                                         display=rx.breakpoints(
                                             initial="none", xs="inline")),
                              aria_label=section.download_label,
                              title=section.download_label, variant="soft",
                              color_scheme="gray", size="1",
                              margin_right="0.75rem",
                              on_click=rx.download(url=section.download_url))),
            rx.cond(section.enabled,
                    rx.badge("on", color_scheme="green", variant="soft"),
                    rx.badge("off", color_scheme="gray", variant="soft")),
            rx.switch(checked=section.enabled,
                      on_change=lambda value: AdminState.set_plugin_enabled(
                          section.name, value),
                      id="switch-" + section.name,
                      aria_label="Turn the plugin on or off"),
            spacing="2", align="center", width="100%"),
        plugin_detail("Package", rx.cond(
            section.version != "", section.package + " " + section.version,
            section.package)),
        plugin_detail("Triggers", section.triggers),
        plugin_detail("Skills", section.skills),
        # Everything but the summary above is behind "Settings", collapsed
        # until opened: a page of plugins reads as a list of cards.
        rx.cond(
            (section.description != "") | section.supports_sign_in
            | (section.fields.length() > 0) | (section.actions.length() > 0),
            rx.el.details(
                rx.el.summary(
                    rx.hstack(rx.icon("chevron-right", size=15,
                                      class_name="details-chevron"),
                              rx.icon("settings", size=15),
                              rx.text("Settings", font_weight="600",
                                      font_size="0.88rem"),
                              spacing="2", align="center"),
                    cursor="pointer", class_name="markdown-panel-summary"),
                rx.vstack(
                    # Open while a plugin that signs in has nobody signed in, or one
                    # that signs users in is off, which is when its setup steps are
                    # still ahead; collapsed after that.
                    rx.cond(section.description != "",
                            markdown_panel("How to set it up", section.description,
                                           icon="book-open",
                                           open_=(section.supports_sign_in
                                                  & (section.signed_in_as == ""))
                                           | (section.signs_in_users
                                              & ~section.enabled))),
                    rx.cond(section.supports_sign_in, plugin_sign_in(section)),
                    rx.cond(
                        section.fields.length() > 0,
                        rx.vstack(
                            rx.foreach(section.fields,
                                       lambda item: plugin_setting_field(section.name, item)),
                            # Before saving: an action tests what was just typed above.
                            rx.cond(section.actions.length() >
                                    0, plugin_actions(section)),
                            rx.button(rx.icon("save", size=16), "Save settings",
                                      variant="outline",
                                      on_click=AdminState.save_plugin_settings(section.name)),
                            rx.cond(section.signs_in_users & section.enabled,
                                    rx.text("Codee tests the values with a sign-in "
                                            "first. Then all other people must "
                                            "sign in again.",
                                            color=MUTED, font_size="0.82rem")),
                            spacing="3", align="start", width="100%",
                            padding_top="0.75rem", border_top=BORDER)),
                    # A plugin with actions but no settings still gets its buttons.
                    rx.cond((section.actions.length() > 0) & (section.fields.length() == 0),
                            plugin_actions(section)),
                    spacing="3", align="start", width="100%",
                    padding_top="0.75rem"),
                width="100%", padding_top="0.75rem", border_top=BORDER)),
        spacing="3", align="start", width="100%",
        padding="1.25rem", background=SURFACE, border=BORDER,
        opacity=rx.cond(section.enabled, "1", "0.75"))


def plugin_log_entry(entry: PluginLogEntry) -> rx.Component:
    status = rx.match(entry.status,
                      ("ok", rx.badge("match", color_scheme="green")),
                      ("error", rx.badge("error", color_scheme="red")),
                      rx.badge("no match", color_scheme="gray"))
    return rx.vstack(
        rx.hstack(status,
                  rx.text(entry.time, color=MUTED, font_size="0.78rem"),
                  spacing="2", align="center"),
        rx.text(entry.title, font_weight="600", font_size="0.88rem"),
        rx.cond(entry.detail != "",
                rx.box(entry.detail, white_space="pre-wrap",
                       font_family="IBM Plex Mono, monospace",
                       font_size="0.78rem", color=MUTED, width="100%")),
        spacing="1", align="start", width="100%",
        padding="0.75rem 0", border_bottom=BORDER)


def plugin_log_dialog() -> rx.Component:
    return rx.dialog.root(
        rx.dialog.content(
            rx.hstack(
                rx.dialog.title(AdminState.plugin_log_title, margin="0"),
                rx.spacer(),
                rx.button(rx.icon("refresh-cw", size=14), "Refresh",
                          variant="soft", size="1",
                          loading=AdminState.plugin_log_loading,
                          on_click=AdminState.load_plugin_log),
                rx.dialog.close(rx.icon_button(rx.icon("x", size=16),
                                               variant="ghost",
                                               aria_label="Close")),
                align="center", width="100%"),
            rx.cond(AdminState.plugin_log_error != "",
                    rx.callout(AdminState.plugin_log_error,
                               icon="circle-alert", color_scheme="red",
                               size="1", width="100%", margin_top="0.75rem")),
            rx.scroll_area(
                rx.cond(
                    AdminState.plugin_log_entries.length() > 0,
                    rx.vstack(rx.foreach(AdminState.plugin_log_entries,
                                         plugin_log_entry),
                              spacing="0", width="100%"),
                    rx.cond(AdminState.plugin_log_loading,
                            rx.text("Loading…", color=MUTED),
                            rx.text("Nothing logged yet.", color=MUTED,
                                    padding="1rem 0"))),
                type="auto", scrollbars="vertical", max_height="70vh",
                margin_top="0.75rem"),
            max_width="56rem"),
        open=AdminState.plugin_log_open,
        on_open_change=AdminState.set_plugin_log_open)


def turn_off_sign_in_dialog() -> rx.Component:
    return rx.alert_dialog.root(
        rx.alert_dialog.content(
            rx.alert_dialog.title("Turn off ", AdminState.turn_off_label, "?"),
            rx.alert_dialog.description(
                "Codee will not ask anyone to sign in. Everyone who can reach ",
                rx.text.strong(AdminState.turn_off_address),
                " can open this Codee and run agents on its host."),
            rx.hstack(
                rx.alert_dialog.cancel(rx.button("Cancel", variant="soft",
                                                 color_scheme="gray")),
                rx.alert_dialog.action(rx.button(
                    "Turn off", color_scheme="red",
                    on_click=AdminState.turn_off_sign_in)),
                spacing="3", justify="end", margin_top="1.25rem", width="100%"),
            # Radix gives the focus back only to a trigger inside the dialog root.
            on_close_auto_focus=rx.call_script(
                "document.getElementById('switch-"
                f"{AdminState.turn_off_name}')?.focus()"),
            max_width="28rem", overflow_wrap="anywhere"),
        open=AdminState.turn_off_open,
        on_open_change=AdminState.set_turn_off_open)


def plugins_page() -> rx.Component:
    return shell(rx.vstack(
        page_header("Plugins", ""),
        rx.foreach(AdminState.plugin_errors,
                   lambda error: rx.callout(error, icon="circle-alert",
                                            color_scheme="red", size="1",
                                            width="100%")),
        plugin_log_dialog(),
        turn_off_sign_in_dialog(),
        rx.cond(AdminState.plugin_sections.length() > 0,
                rx.vstack(rx.foreach(AdminState.plugin_sections, plugin_card),
                          spacing="4", width="100%"),
                rx.vstack(
                    empty_state("plug", "No plugins installed."),
                    rx.text("A plugin is a Python package: install it with ",
                            rx.code("uv add <package>"),
                            " in the Codee project and restart Codee.",
                            color=MUTED, font_size="0.85rem"),
                    spacing="3", width="100%")),
        spacing="4", align="start", width="100%"))


def settings_page() -> rx.Component:
    jira = TasksProvider.JIRA
    jira_fields = rx.vstack(
        field("Base URL", rx.input(value=AdminState.jira_base_url,
                                   on_change=AdminState.set_jira_base_url,
                                   placeholder="https://your-company.atlassian.net",
                                   width="100%"),
              credential_hint(jira, "base_url")),
        field("API Token Owner Email",
              rx.input(value=AdminState.jira_account_email,
                       on_change=AdminState.set_jira_account_email,
                       placeholder="agent@example.com", width="100%"),
              credential_hint(jira, "account_email")),
        field("API token", rx.input(value=AdminState.jira_api_token,
                                    on_change=AdminState.set_jira_api_token, type="password", width="100%")),
        field("Project key", rx.input(value=AdminState.jira_project,
                                      on_change=AdminState.set_jira_project,
                                      placeholder="MYPRJ", width="100%"),
              credential_hint(jira, "project")),
        spacing="4", width="100%")
    return shell(rx.vstack(
        page_header(
            "Settings", ""),
        rx.box(
            rx.heading("Coding agent", size="4", margin_bottom="1rem"),
            rx.vstack(
                field("Default agent",
                      rx.grid(
                          rx.select(
                              list(AGENT_NAMES),
                              value=AdminState.coding_agent,
                              on_change=AdminState.set_coding_agent,
                              width="100%"),
                          rx.button(rx.icon("messages-square", size=16),
                                    "Test conversation", variant="outline",
                                    white_space="nowrap",
                                    on_click=AdminState.open_agent_test),
                          grid_template_columns=rx.breakpoints(
                              initial="minmax(0, 1fr)",
                              md="minmax(0, 1fr) auto"),
                          width="100%", gap="0.75rem")),
                field("Max parallel tasks",
                      rx.input(value=AdminState.max_parallel_agents,
                               on_change=AdminState.set_max_parallel_agents,
                               type="number", min=1, width="100%"),
                      rx.text("How many task agents may run at once.",
                              color=MUTED, font_size="0.82rem")),
                # Only Copilot has advanced settings so far, so the section
                # would be empty on a machine without it.
                coding_agent_advanced() if GITHUB_COPILOT_AVAILABLE
                else rx.fragment(),
                spacing="4", width="100%"),
            padding="1.25rem", background=SURFACE, border=BORDER, width="100%"),
        # Decided when the page is built rather than with an rx.cond, because
        # which agents a machine has is not state: there is no event that could
        # ever flip it, and nothing on the page should be able to.
        claude_code_setting() if CLAUDE_CODE_AVAILABLE else rx.fragment(),
        codex_setting() if CODEX_AVAILABLE else rx.fragment(),
        rx.box(
            rx.heading("Tasks provider", size="4", margin_bottom="1rem"),
            field("Provider", rx.select(["jira", "azure_devops"], value=AdminState.tasks_provider,
                                        on_change=AdminState.set_tasks_provider, width="100%")),
            rx.box(rx.cond(AdminState.tasks_provider == "jira",
                   jira_fields, azure_fields()), margin_top="1rem"),
            rx.box(work_items_setting(), margin_top="1.25rem"),
            rx.box(task_filter_setting(), margin_top="1.25rem"),
            rx.box(tasks_mcp_setup(), margin_top="1.25rem"),
            rx.box(tasks_verification(), margin_top="1.25rem"),
            padding="1.25rem", background=SURFACE, border=BORDER, width="100%"),
        history_settings(),
        rx.button(rx.icon("save", size=16), "Save settings",
                  on_click=AdminState.save_settings),
        agent_test_dialog(),
        spacing="5", align="start", width="100%"))


def integrations_page() -> rx.Component:
    return shell(rx.vstack(
        page_header(
            "Integrations",
            "MCP servers that Codee gives to its coding agents. Codee signs in "
            "once and keeps the tokens fresh, so every agent can use the "
            "server."),
        integrations_view(),
        spacing="5", align="start", width="100%"))


# The hover tooltip every status node shares: one `::after` whose text is a
# custom property the node carries, because the graph is drawn by React Flow
# from plain dicts and a node cannot bring a component of its own.
def _workflow_node_tooltip(
    content: str, border_color: str, white_space: str = "normal"
) -> dict[str, str]:
    return {
        "content": content,
        "position": "absolute",
        "bottom": "calc(100% + 8px)",
        "left": "50%",
        "transform": "translateX(-50%)",
        "background": "var(--codee-surface)",
        "border": f"1px solid {border_color}",
        "border_radius": "4px",
        "box_shadow": "0 8px 24px rgba(0, 0, 0, 0.28)",
        "color": "var(--codee-text)",
        "font_family": "IBM Plex Sans, sans-serif",
        "font_size": "0.75rem",
        "font_weight": "500",
        "line_height": "1.45",
        "padding": "0.35rem 0.55rem",
        "text_align": "left",
        "white_space": white_space,
        "width": "max-content",
        "max_width": "18rem",
        "opacity": "0",
        "pointer_events": "none",
        "transition": "opacity 0.12s ease",
        "z_index": "5",
    }


# Lighting the hovered transition up has to be done per transition rather than
# with a bare `:hover`: a long forward or a return arrow is drawn as two or
# three separate edges routed through invisible waypoints, and hovering one
# segment has to raise all of them. Each segment carries a `workflow-edge--gN`
# group class, and these rules pair each group with a `:has()` test on the
# canvas, so the whole group brightens while every other line fades back.
def _workflow_edge_hover_styles() -> dict[str, dict[str, str]]:
    styles: dict[str, dict[str, str]] = {}
    for index in range(WORKFLOW_HIGHLIGHT_GROUPS):
        group = f".workflow-edge--g{index}"
        hovered = f".react-flow:has({group}:hover)"
        styles[f"{hovered} .react-flow__edge:not({group})"] = {
            "opacity": "0.13",
        }
        styles[f"{hovered} {group} .react-flow__edge-path"] = {
            "stroke_width": "4 !important",
            "stroke_dasharray": "10 8 !important",
            "animation": "codee-edge-flow 0.6s linear infinite",
            "filter": "drop-shadow(0 0 6px currentColor)",
        }
    return styles


def _radix_scale(role: str, color: str) -> dict[str, str]:
    """Point one of Radix's semantic scales (gray, accent) at another palette."""
    steps = [str(step) for step in range(1, 13)]
    names = [*steps, *(f"a{step}" for step in steps),
             "contrast", "surface", "indicator", "track"]
    return {f"--{role}-{name}": f"var(--{color}-{name})" for name in names}


# Dark mode only: a warm near-black with a violet accent. Light mode keeps the
# slate grays and indigo accent set in rxconfig. Applied on the theme root, where
# it outranks Radix's [data-gray-color] / [data-accent-color] rules; components
# given their own color_scheme still redeclare theirs.
DARK_RADIX_PALETTE = {**_radix_scale("gray", "olive"),
                      **_radix_scale("accent", "violet")}


app = rx.App(
    style={
        # App styles are scoped under the theme root's own class, so "&"
        # is that root (the .radix-themes element that carries "dark").
        "&.dark": DARK_RADIX_PALETTE,
        ".markdown-panel-summary": {"list_style": "none"},
        ".markdown-panel-summary::-webkit-details-marker": {"display": "none"},
        ".details-chevron": {"transition": "transform 0.15s ease"},
        "details[open] > .markdown-panel-summary .details-chevron": {
            "transform": "rotate(90deg)",
        },
        "button:not(:disabled), [role='button']:not([aria-disabled='true'])": {
            "cursor": "pointer",
        },
        ".skill-card": {
            "min_height": "17rem",
            "height": "100%",
            "min_width": "0",
            "padding": "1rem",
            "background": SURFACE,
            "border": BORDER,
            "transition": "border-color 0.15s ease, box-shadow 0.15s ease",
        },
        ".skill-card:hover": {
            "border_color": ACCENT,
            "box_shadow": "0 4px 16px rgba(24, 39, 75, 0.08)",
        },
        ".skill-card-head": {"align_items": "flex-start", "min_width": "0"},
        ".skill-card-head > :last-child": {"flex_shrink": "0"},
        ".skill-card-title": {
            "min_width": "0",
            "flex": "1",
            "overflow_wrap": "anywhere",
            "display": "-webkit-box",
            "-webkit-box-orient": "vertical",
            "-webkit-line-clamp": "2",
            "overflow": "hidden",
        },
        ".skill-card-description": {
            "line_height": "1.45",
            "display": "-webkit-box",
            "-webkit-box-orient": "vertical",
            "-webkit-line-clamp": "3",
            "overflow": "hidden",
        },
        ".skill-card-meta, .skill-card-trigger": {"min_width": "0"},
        ".skill-card-trigger > :last-child": {
            "overflow": "hidden", "text_overflow": "ellipsis",
            "white_space": "nowrap", "min_width": "0",
        },
        ".skill-card-action": {"margin_top": "auto"},
        # Expanding halo behind the live dot on in-flight runs.
        "@keyframes codee-ping": {
            "0%": {"transform": "scale(1)", "opacity": "0.55"},
            "70%": {"transform": "scale(2.6)", "opacity": "0"},
            "100%": {"transform": "scale(2.6)", "opacity": "0"},
        },
        "@keyframes codee-breathe": {
            "0%, 100%": {"opacity": "1"},
            "50%": {"opacity": "0.55"},
        },
        "@media (prefers-reduced-motion: reduce)": {
            ".codee-live-dot > *, .codee-breathe": {
                "animation": "none !important",
            },
            # The hovered transition still thickens and the rest still fade;
            # only the marching dashes stop.
            ".react-flow__edge .react-flow__edge-path": {
                "animation": "none !important",
            },
        },
        "button:disabled, [role='button'][aria-disabled='true']": {
            "cursor": "not-allowed",
        },
        ".rt-TextFieldRoot": {
            "background": "var(--codee-surface) !important",
            "color": "var(--codee-text) !important",
            "box_shadow": "inset 0 0 0 1px var(--codee-border)",
        },
        ".rt-TextFieldInput": {"color": "var(--codee-text) !important"},
        ".rt-TextAreaRoot": {
            "background": "var(--codee-surface) !important",
            "color": "var(--codee-text) !important",
        },
        ".rt-SelectTrigger": {
            "background": "var(--codee-surface) !important",
            "color": "var(--codee-text) !important",
            "box_shadow": "inset 0 0 0 1px var(--codee-border)",
        },
        ".workflow-node": {
            "background": "var(--codee-surface)",
            "border": "1px solid var(--codee-border)",
            "border_radius": "6px",
            "color": "var(--codee-text)",
            # A column so the model line can sit under the status name. The
            # status name is an anonymous flex item the node type renders, and
            # the handles are absolutely positioned, so neither is disturbed.
            "display": "flex",
            "flex_direction": "column",
            "font_family": "IBM Plex Sans, sans-serif",
            "font_weight": "600",
            "min_width": "220px",
            "padding": "0.85rem 1rem",
        },
        ".workflow-node--disconnected": {
            "background": "var(--codee-warning-background)",
            "border": "2px solid var(--codee-warning-border)",
        },
        # No `position` here: React Flow places nodes with `position: absolute`
        # and a bare `transform`, so overriding it drops the node into normal
        # flow and shifts every sibling's static position.
        ".workflow-node--human": {
            "background": "var(--codee-human-background)",
            "border": "2px solid var(--codee-human-border)",
            "cursor": "help",
        },
        # The sentence comes from the node's own `--codee-human-action`; the
        # fallback covers a graph generated before the agent was asked for one.
        ".workflow-node--human::after": _workflow_node_tooltip(
            "var(--codee-human-action, 'A person moves this status "
            "forward: no issue-trigger skill handles it.')",
            "var(--codee-human-border)",
        ),
        ".workflow-node--human:hover::after": {"opacity": "1"},
        # A status an issue-trigger skill picks up is worked by an agent, and
        # which agent and model that is only shows on the node itself.
        ".workflow-node--agent": {"cursor": "help"},
        # The model working the status, under its name. `::after` is spoken for
        # by the tooltip, so this is `::before` ordered past the status name,
        # which as an anonymous flex item keeps the default order of 0.
        ".workflow-node--agent::before": {
            "content": "var(--codee-node-model, '')",
            "order": "1",
            "color": "var(--codee-muted)",
            "font_size": "0.75rem",
            "font_weight": "400",
            "line_height": "1.3",
            "margin_top": "0.15rem",
        },
        # Several lines, so the rule keeps the `\A` breaks the node's
        # `--codee-agent-run` carries.
        ".workflow-node--agent::after": _workflow_node_tooltip(
            "var(--codee-agent-run, 'An AI agent works this status.')",
            "var(--codee-border)",
            white_space="pre-line",
        ),
        ".workflow-node--agent:hover::after": {"opacity": "1"},
        ".react-flow__edge.workflow-edge": {
            "cursor": "pointer",
        },
        # Marching dashes along the hovered transition: with several arrows
        # crossing the same stretch of canvas, the direction of travel is the
        # thing a still line cannot show.
        "@keyframes codee-edge-flow": {
            "from": {"stroke_dashoffset": "18"},
            "to": {"stroke_dashoffset": "0"},
        },
        **_workflow_edge_hover_styles(),
        # A person's arrow names no skill, so clicking it opens nothing: only
        # the hover tooltip has anything to say about it.
        ".react-flow__edge.workflow-edge--human": {
            "cursor": "help",
        },
        ".workflow-route-node .react-flow__handle": {
            "border": "0",
            "border_radius": "0",
            "height": "2px",
            "left": "50%",
            "min_height": "2px",
            "min_width": "6px",
            "right": "auto",
            "transform": "translate(-50%, -50%)",
            "width": "6px",
        },
        ".workflow-route-node--forward .react-flow__handle": {
            "background": "#2f6fd6",
        },
        ".workflow-route-node--return .react-flow__handle": {
            "background": "#e26128",
        },
    },
    stylesheets=[
        "https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600;700&family=Inter:wght@400;500;600;700&display=swap"
    ],
    head_components=[
        rx.el.link(rel="icon", type="image/svg+xml", href=FAVICON),
        rx.el.script(PAGE_SCRIPT),
    ],
    # Serves the OAuth callback route on the same origin as the UI; Reflex
    # mounts itself underneath, so every other path still reaches the pages.
    # The last item gets the complete app, so SignInGate sees each request.
    api_transformer=[api_app, SignInGate],
)
# By default, Reflex accepts a live connection from each web site.
app.sio.eio.cors_allowed_origins = (
    lambda origin, environ: is_own_origin(origin, environ.get("HTTP_HOST", "")))
app.add_page(dashboard_page, route="/", title="Dashboard | Codee",
             on_load=[AdminState.load_dashboard_page, ChatState.follow,
                      AdminState.load_skill_conflicts])
app.add_page(chat_page, route=CHAT_ROUTE, title="Chat | Codee",
             on_load=[ChatState.follow, AdminState.load_skill_conflicts])
app.add_page(skills_page, route="/skills", title="Skills | Codee",
             on_load=[AdminState.load_skills, AdminState.load_agent_models])
app.add_page(plugins_page, route="/plugins", title="Plugins | Codee",
             on_load=[AdminState.load_plugins_page,
                      AdminState.load_skill_conflicts])
app.add_page(workflow_page, route="/workflow", title="Workflow | Codee",
             on_load=[AdminState.load_workflow,
                      AdminState.load_workflow_model,
                      AdminState.load_skill_conflicts])
app.add_page(memory_page, route="/memory", title="Memory | Codee",
             on_load=[AdminState.load_memories,
                      AdminState.load_skill_conflicts])
app.add_page(repositories_page, route="/repositories",
             title="Repositories | Codee",
             on_load=[AdminState.load_repositories,
                      AdminState.load_skill_conflicts])
app.add_page(runs_page, route="/runs", title="Runs | Codee",
             on_load=[AdminState.poll_runs,
                      AdminState.load_skill_conflicts])
app.add_page(task_history_page, route=TASK_HISTORY_ROUTE,
             title="Task history | Codee",
             on_load=[TaskHistoryState.follow,
                      AdminState.load_skill_conflicts])
app.add_page(sessions_page, route="/sessions",
             title="Sessions | Codee",
             on_load=[AdminState.load_settings,
                      AdminState.load_skill_conflicts])
app.add_page(settings_page, route="/settings",
             title="Settings | Codee",
             on_load=[AdminState.load_settings_page,
                      AdminState.load_skill_conflicts])
app.add_page(integrations_page, route=INTEGRATIONS_ROUTE,
             title="Integrations | Codee",
             on_load=[IntegrationsState.open_page,
                      AdminState.load_skill_conflicts])
