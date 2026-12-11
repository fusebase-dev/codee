from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from codee_main_context.context import (
    codee_issue_types, data_dir, load_settings, project_root,
    skills_dir as default_skills_dir)

REPO_ROOT = project_root()
SKILLS_DIR = default_skills_dir(REPO_ROOT)
# The same rules as ``safe_load``, in C if available: many times faster, and the
# page of a task reads the skills while a person waits.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def configured_issue_types() -> tuple[str, ...]:
    """The Codee work items a skill may declare, per the tasks provider settings.

    Read from disk rather than cached: the executor polls in a loop and the
    settings page can add a work item under it, and a skill written for that
    new work item has to start matching on the next tick rather than after a
    restart. Always contains story and task, whatever the file says.
    """
    return codee_issue_types(load_settings(data_dir()))


@dataclass(frozen=True)
class IssueTriggeredSkill:
    name: str
    slug: str
    path: Path
    statuses: tuple[str, ...]
    issue_type: str
    model: str = ""
    # The reasoning effort (``effort``), empty for the model's default.
    effort: str = ""
    # The context window (``x-codee-context-tier``), empty for the default one.
    context_tier: str = ""
    # The agent this skill asks to be run by (``x-codee-agent``), empty when it
    # names none and the default agent from Settings should drive it.
    agent: str = ""
    # What the skill calls the value it's invoked with (``argument-hint:
    # <STORY_ID>``), empty when it names none. Agents that spell the invocation
    # out instead of sending a slash command label the task id with it.
    argument_name: str = ""


def find_issue_triggered_skills(
    skills_dir: Path = SKILLS_DIR,
    issue_types: tuple[str, ...] | None = None,
) -> list[IssueTriggeredSkill]:
    """Load valid issue-triggered skills from skill frontmatter.

    ``issue_types`` is the set of Codee work items a skill may trigger on,
    defaulting to what Settings configures. Passed in by callers that already
    hold the settings, so one page load doesn't re-read the file per call.
    """
    if issue_types is None:
        issue_types = configured_issue_types()
    allowed = ", ".join(issue_types) or "none"
    skills: list[IssueTriggeredSkill] = []
    for path in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            metadata = _parse_frontmatter(path.read_text())
        except (OSError, yaml.YAMLError) as exc:
            print(f"[issue_skills] Failed to read {path}: {exc}")
            continue

        if str(metadata.get("x-codee-trigger", "")).strip().lower() != "issue":
            continue
        if metadata.get("disable-model-invocation") is not True:
            print(
                f"[issue_skills] ERROR: {path} declares x-codee-trigger: issue but is "
                "missing disable-model-invocation: true; skipping."
            )
            continue

        statuses = _status_values(metadata.get("x-codee-issue-status"))
        if not statuses:
            print(
                f"[issue_skills] ERROR: {path} declares x-codee-trigger: issue but is "
                "missing x-codee-issue-status; skipping."
            )
            continue

        raw_issue_type = metadata.get("x-codee-issue-type")
        issue_type = str(raw_issue_type).strip().lower()
        if not isinstance(raw_issue_type, str) or issue_type not in issue_types:
            print(
                f"[issue_skills] ERROR: {path} declares x-codee-trigger: issue but "
                f"x-codee-issue-type must be one of {allowed}; skipping."
            )
            continue
        skills.append(IssueTriggeredSkill(
            name=str(metadata.get("name", path.parent.name)
                     ).strip() or path.parent.name,
            slug=path.parent.name,
            path=path,
            statuses=statuses,
            issue_type=issue_type,
            model=str(metadata.get("model", "")).strip(),
            effort=str(metadata.get("effort", "") or "").strip(),
            context_tier=str(metadata.get("x-codee-context-tier", "") or "").strip(),
            agent=str(metadata.get("x-codee-agent", "") or "").strip(),
            argument_name=_argument_name(metadata.get("argument-hint")),
        ))
    return skills


def issue_statuses(skills: list[IssueTriggeredSkill]) -> list[str]:
    """Return unique configured statuses while preserving declaration order."""
    return list(dict.fromkeys(status for skill in skills for status in skill.statuses))


def match_issue_skill(
    skills: list[IssueTriggeredSkill], status: str, issue_type: str
) -> IssueTriggeredSkill | None:
    """Find the skill matching both status and issue type.

    None when two skills claim the same pair: which one runs would come down
    to how their folders sort, so neither does until the conflict, which the
    Skills page shows, is resolved.
    """
    normalized_status = status.casefold()
    normalized_issue_type = issue_type.casefold()

    matches = [
        skill for skill in skills
        if skill.issue_type.casefold() == normalized_issue_type
        and any(value.casefold() == normalized_status for value in skill.statuses)
    ]
    if len(matches) > 1:
        print(
            f"[issue_skills] ERROR: {', '.join(skill.slug for skill in matches)} "
            f"all trigger on {issue_type} in status {status}; running none."
        )
        return None
    return matches[0] if matches else None


def issue_skill_conflicts(
    skills: list[IssueTriggeredSkill],
) -> dict[str, list[str]]:
    """slug -> one message per other skill it shares a work item status with.

    Two skills conflict when they trigger on the same issue type in at least
    one common status; only the slugs that do are in the result.
    """
    conflicts: dict[str, list[str]] = {}
    for index, skill in enumerate(skills):
        statuses = {status.casefold(): status for status in skill.statuses}
        for other in skills[index + 1:]:
            if other.issue_type.casefold() != skill.issue_type.casefold():
                continue
            shared = [statuses[key] for key in dict.fromkeys(
                status.casefold() for status in other.statuses)
                if key in statuses]
            if not shared:
                continue
            where = f"{skill.issue_type} in {', '.join(shared)}"
            conflicts.setdefault(skill.slug, []).append(
                f"Conflicts with {other.slug} on {where}")
            conflicts.setdefault(other.slug, []).append(
                f"Conflicts with {skill.slug} on {where}")
    return conflicts


def _parse_frontmatter(contents: str) -> dict[str, Any]:
    if not contents.startswith("---"):
        return {}
    parts = contents.split("---", 2)
    if len(parts) < 3:
        return {}
    parsed = yaml.load(parts[1], Loader=_YAML_LOADER) or {}
    return parsed if isinstance(parsed, dict) else {}


def skill_argument_name(path: Path) -> str:
    """``_argument_name`` of the skill file ``path``, empty if it's broken."""
    try:
        return _argument_name(
            _parse_frontmatter(path.read_text()).get("argument-hint"))
    except (OSError, ValueError, yaml.YAMLError):
        return ""


def _argument_name(value: Any) -> str:
    """The name a skill's ``argument-hint`` gives its first argument.

    ``<STORY_ID>`` names ``STORY_ID`` and ``<TASK_ID> [continue]`` names
    ``TASK_ID``: an issue trigger passes exactly one value, and that value is
    the first the hint describes. Anything optional behind it is the skill's
    own business and never reaches the invocation.
    """
    words = str(value or "").strip().split()
    return words[0].strip("<>[]").strip() if words else ""


def _status_values(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    return tuple(
        status for item in values
        if item is not None and (status := str(item).strip())
    )
