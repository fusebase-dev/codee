import math
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from codee_main_context.context import (
    Settings, TasksProvider, WorkItemMapping, codee_work_items, task_filter,
    work_item_mappings)
from codee_main_context.logging import get_logger
from codee_tasks_abstract.comment_html import convert_comment
from codee_tasks_abstract.history import (
    ChangedTask, TaskComment, TaskHistory, TaskMove)
from codee_tasks_abstract.provider import (
    AbstractTasksProvider, McpServer, Task, TasksProviderError,
    merge_work_item_tasks)


log = get_logger(__name__)

# Atlassian's own MCP server, run straight from PyPI through `uvx` so the only
# thing that has to exist on the machine is uv — no install step to keep in sync
# with the credentials below.
MCP_SERVER_PACKAGE = "mcp-atlassian"

HISTORY_FIELDS = ["summary", "issuetype", "status", "parent", "created",
                  "creator", "updated", "comment"]
# How many issues one request reads in full, and how many comments.
HISTORY_PAGE = 100


def _describe_task(task: Task) -> str:
    """One task as a log fragment: what it is and what Codee decided it is."""
    return f"{task.key} [{task.status}/{task.issue_type}]"


def _quote_jql(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _describe_error(exc: requests.RequestException) -> str:
    """Turn a failed request into something a user can act on.

    JIRA answers a bad token, an unknown project or a malformed JQL with the
    same 400/401 status and puts the actual reason in the body, so the status
    alone would tell the settings page nothing.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return str(exc)
    try:
        payload = response.json()
    except ValueError:
        detail = response.text.strip()
    else:
        messages = list(payload.get("errorMessages") or [])
        messages += [f"{field}: {message}"
                     for field, message in (payload.get("errors") or {}).items()]
        detail = "; ".join(messages)
    return f"JIRA returned HTTP {response.status_code}" + (
        f": {detail[:300]}" if detail else "")


def _utc(value: str | int) -> str:
    """A time of JIRA as ISO 8601 in UTC.

    An issue has its times as text. The bulk changelog has milliseconds.
    """
    if isinstance(value, int):
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()


class JiraTasksProvider(AbstractTasksProvider):
    """Fetches AI-owned issues from JIRA and maps them to provider-agnostic Tasks."""

    DISPLAY_NAME = "Jira"
    MCP_SERVER_NAME = "mcp-atlassian"

    # The account of the API token, read once when a history needs it.
    _account_id = ""

    def __init__(self, settings: Settings):
        creds = settings.credentials.get(TasksProvider.JIRA.value, {})
        self._base_url = creds.get("base_url")
        # Only ever the HTTP Basic username: JIRA Cloud signs a request as the
        # account the API token belongs to, and rejects the token on its own.
        # It is not an assignee filter — see ``_build_jql``.
        self._user_email = creds.get("account_email")
        self._api_token = creds.get("api_token")
        self._project = creds.get("project")
        # How each Codee work item is picked out of JIRA: a list of issue types,
        # or a JQL condition of the user's own. One query is built per work
        # item, so what an issue comes back as is settled by the query that
        # found it. The reverse type map is still needed for the issues no
        # query asked for — a parent is fetched without a type filter.
        self._work_items = work_item_mappings(settings, TasksProvider.JIRA)
        self._codee_types = codee_work_items(self._work_items)
        # The same mapping read as a set of backend types: an issue whose
        # parent is one of them is left to that parent's own run. Only the
        # types are in it — ``codee_work_items`` leaves out the work items
        # selected by a JQL condition, which is also what the executor's rule
        # is defined in terms of.
        self._codee_parent_types = frozenset(self._codee_types)
        # An extra JQL condition the user narrowed the poll with, empty unless
        # one was configured. Kept as written: it is theirs to get right, and
        # JIRA says what is wrong with it far better than a parser here could.
        self._task_filter = task_filter(settings, TasksProvider.JIRA)

    def is_configured(self) -> bool:
        return bool(self._user_email and self._api_token)

    def describe(self) -> str:
        types = ", ".join(self._describe_work_items()) or "no issue types"
        # The filter only gets a mention when there is one: it is off for most
        # installations, and "filter none" reads like a setting gone wrong.
        extra = f", filter {self._task_filter}" if self._task_filter else ""
        return (f"JIRA {self._base_url} "
                f"(project {self._project}, work items {types}{extra})")

    def _describe_work_items(self) -> list[str]:
        """Each work item as "name: how it is selected", for a log line.

        A query is named rather than quoted: it can be a paragraph of JQL, and
        the point of this line is what Codee is pointed at, not the filter's
        small print — which the debug log prints in full anyway.
        """
        return [f"{mapping.name} (custom JQL)" if mapping.is_query
                else f"{mapping.name} ({', '.join(mapping.types)})"
                for mapping in self._work_items]

    def task_url(self, key: str) -> str:
        """JIRA's own browse link, which resolves an issue key from any project."""
        if not (self._base_url and key):
            return ""
        return f"{self._base_url.rstrip('/')}/browse/{quote(key, safe='')}"

    def mcp_server(self) -> McpServer | None:
        """mcp-atlassian, wired to the same account the executor polls with.

        The base URL matters here in a way it doesn't for ``is_configured``: the
        server is a separate process that gets no chance to ask for it later, so
        an incomplete set of credentials yields no server at all rather than one
        that fails on first use.
        """
        if not (self._base_url and self._user_email and self._api_token):
            return None
        return McpServer(
            name=self.MCP_SERVER_NAME,
            command="uvx",
            args=[MCP_SERVER_PACKAGE],
            env={
                "JIRA_URL": self._base_url,
                "JIRA_USERNAME": self._user_email,
                "JIRA_API_TOKEN": self._api_token,
            },
            requires="It runs through `uvx`, so uv has to be installed "
                     "wherever the coding agent runs.",
        )

    def mcp_check_steps(self, summary: str) -> list[str] | None:
        """Create an issue in the polled project, then close it again.

        Between them the two steps cover everything the executor asks of JIRA:
        it reads issues in this project and moves them along their workflow.
        Nothing is said about the assignee, because nothing depends on it —
        the poll below does not filter on one. Which resolution the project
        calls "closed" varies, so the step names both rather than a status that
        may not exist here.
        """
        if not self._project:
            return None
        return [
            f'Create a new Task in JIRA project {self._project} with the '
            f'summary "{summary}".',
            "Move that issue to a Done or Cancelled status — whichever its "
            "workflow offers — so it does not stay open.",
        ]

    def get_tasks(self, statuses: list[str],
                  raise_errors: bool = False) -> list[Task]:
        """Fetch the Codee issues sitting in the configured statuses.

        One query per Codee work item rather than one for all of them. A work
        item selected by a JQL condition of the user's own can only be
        recognized by asking JIRA for it on its own terms — nothing in an issue
        says which condition matched it — and once one work item needs its own
        query they all do, or two of them would be ordered against each other
        by an accident of which path they took.

        Each query also gets its own page of results, so a work item with a
        hundred issues waiting cannot crowd another out of the poll.
        """
        # Nothing is waiting on an issue, so there is no request worth making.
        # The settings check passes no statuses too, but there the whole point
        # is to reach JIRA, so it queries without a status filter.
        if not statuses and not raise_errors:
            return []
        return merge_work_item_tasks([
            self._fetch_work_item(mapping, statuses, raise_errors)
            for mapping in self._work_items
        ])

    def _fetch_work_item(self, mapping: WorkItemMapping, statuses: list[str],
                         raise_errors: bool) -> list[Task]:
        """One Codee work item's issues, under the name its query was built for.

        A failure is that work item's alone when the executor is asking: the
        rest of the poll is still worth having, and a mistyped condition on one
        work item must not stop the others being worked. The settings check
        asks for the opposite — there the failure is the answer.
        """
        if not (mapping.is_query or mapping.types):
            # Nothing to ask for. Querying anyway would drop the type clause
            # and hand back the whole project. Only a hand-edited settings file
            # gets here — the reader drops such a row, and the settings page
            # refuses to save one.
            return []
        url = f"{self._base_url}/rest/api/3/search/jql"
        params = {
            "jql": self._build_jql(mapping, statuses),
            "fields": "key,summary,status,issuetype,parent,labels,priority",
            "maxResults": 50,
        }
        # The query verbatim, because "Codee isn't picking up my issue" is
        # answered by reading it: the project, what this work item resolved to,
        # the statuses the skills asked for and the custom filter from Settings
        # are all in this one string.
        log.debug("JQL for work item %s: %s", mapping.name, params["jql"])

        # Every page, not just the first: issues the executor skips (children
        # of a story Codee owns) still match the query, and fifty of them used
        # to fill the only page and hide a newer task behind them. The
        # connection check queries without statuses, so it keeps to one page
        # rather than walking the whole project.
        issues: list[dict] = []
        while True:
            try:
                resp = requests.get(
                    url,
                    params=params,
                    auth=(self._user_email, self._api_token),
                    headers={"Accept": "application/json"},
                    timeout=30,
                )
                resp.raise_for_status()
                data = resp.json()
            except requests.RequestException as exc:
                if raise_errors:
                    raise TasksProviderError(_describe_error(exc)) from exc
                log.error("JIRA API error for work item %s: %s",
                          mapping.name, _describe_error(exc))
                return []
            issues.extend(data.get("issues", []))
            next_page = data.get("nextPageToken")
            if not (statuses and next_page):
                break
            params["nextPageToken"] = next_page

        tasks = [self._to_task(issue, mapping.name) for issue in issues]
        log.debug("JQL for work item %s matched %d issue(s)%s", mapping.name,
                  len(tasks),
                  ": " + ", ".join(_describe_task(task) for task in tasks)
                  if tasks else "")
        return tasks

    def _build_jql(self, mapping: WorkItemMapping, statuses: list[str]) -> str:
        """JQL for one Codee work item, highest priority first, then oldest.

        There is no assignee clause: what hands an issue to Codee is its type
        and its status, not who it is assigned to. So an issue a human still
        owns is picked up the moment it reaches a status one of the skills
        triggers on, which is what makes those statuses the handover — they
        have to be ones only Codee's workflow uses.

        With no statuses the clause is dropped rather than left empty: an
        ``in ()`` is a JQL syntax error, and the only caller that asks for no
        statuses is the connection check, which wants every issue it can see.
        """
        status_clause = ""
        if statuses:
            quoted_statuses = ", ".join(
                _quote_jql(status) for status in statuses)
            status_clause = f'AND status in ({quoted_statuses}) '
        return (
            f'project = {self._project} '
            f'{self._build_work_item_clause(mapping)}'
            f'{status_clause}'
            f'{self._build_filter_clause()}'
            f'ORDER BY priority DESC, created ASC'
        )

    def _build_filter_clause(self) -> str:
        """The custom JQL from Settings, ANDed onto the clauses above.

        Bracketed, because a filter is a whole condition rather than a single
        term: an unparenthesized ``a = 1 OR b = 2`` would bind its OR across
        the project and type clauses and hand back issues Codee does not own.
        """
        if not self._task_filter:
            return ""
        return f'AND ({self._task_filter}) '

    def _build_work_item_clause(self, mapping: WorkItemMapping) -> str:
        """What narrows the query to one Codee work item.

        Its issue types, or the JQL the user wrote for it instead. Narrowing
        the query rather than filtering the response is what keeps an issue
        Codee was never pointed at from consuming one of the 50 rows a page
        returns.

        A custom condition is bracketed, like the filter below and for the same
        reason: an unparenthesized ``a = 1 OR b = 2`` would bind its OR across
        the project and status clauses and hand back issues Codee does not own.
        """
        if mapping.is_query:
            return f'AND ({mapping.query}) '
        quoted = ", ".join(_quote_jql(issue_type)
                           for issue_type in mapping.types)
        return f'AND issuetype in ({quoted}) '

    def _codee_issue_type(self, issue_type: str) -> str:
        """The Codee work item this JIRA issue type was mapped to.

        Only for the issues nothing queried for: a parent is not type-filtered,
        and this is what lets the story above a Codee task pass through
        recognizably. The issues the poll asked for are named by the work item
        whose query returned them instead.

        An unmapped type keeps the name JIRA gave it — which is also what a
        parent of a work item selected by a custom JQL condition gets, since
        the types such a condition matches are the query's business and not
        written down anywhere Codee can read.
        """
        return self._codee_types.get(issue_type.casefold(), issue_type)

    def work_item_types_scope(self) -> str:
        """Which project the types come from — the one the JQL is bound to.

        Worth saying out loud: a team-managed project defines its own handful
        of types while the site next door has dozens, and "why is my type
        missing" is almost always "that type lives in another project".
        """
        if self._project:
            return f"project {self._project}"
        return "every project on the site"

    def list_work_item_types(self) -> list[str]:
        """The issue types the configured project offers, else the whole site's.

        The project is the useful answer — mapping a Codee work item to a type
        the polled project doesn't define would give the JQL above nothing to
        match. Without a project key there is still something worth listing, so
        it falls back to every type defined on the site.
        """
        if not (self._base_url and self._user_email and self._api_token):
            raise TasksProviderError(
                "Fill in base URL, API Token Owner Email and API token first.")
        if self._project:
            url = f"{self._base_url}/rest/api/3/project/{self._project}"
        else:
            url = f"{self._base_url}/rest/api/3/issuetype"
        try:
            resp = requests.get(
                url,
                auth=(self._user_email, self._api_token),
                headers={"Accept": "application/json"},
                timeout=30,
            )
            resp.raise_for_status()
            payload = resp.json()
        except requests.RequestException as exc:
            raise TasksProviderError(_describe_error(exc)) from exc
        except ValueError as exc:
            raise TasksProviderError(
                f"JIRA returned something that is not JSON: {exc}") from exc
        # The project endpoint nests them, the site-wide one returns them flat.
        entries = payload.get("issueTypes", []) if isinstance(
            payload, dict) else payload
        names = {str(entry.get("name", "")).strip()
                 for entry in entries or [] if isinstance(entry, dict)}
        resolved = sorted((name for name in names if name), key=str.casefold)
        log.debug("%s offers %d issue type(s): %s", url, len(resolved),
                  ", ".join(resolved))
        return resolved

    def _to_task(self, issue: dict, issue_type: str = "") -> Task:
        """One issue as the executor reads it.

        ``issue_type`` is the Codee work item whose query returned it, which is
        the only thing that can name an issue a custom condition matched.
        Left out for a parent, which no query asked for: it falls back to
        whichever work item claims the type JIRA gave it.
        """
        fields = issue.get("fields", {})
        parent_issue = fields.get("parent")
        jira_type = fields.get("issuetype", {}).get("name", "")
        return Task(
            key=issue["key"],
            summary=fields.get("summary", ""),
            status=fields.get("status", {}).get("name", ""),
            work_item_type=jira_type,
            codee_work_item_types=self._codee_parent_types,
            issue_type=issue_type or self._codee_issue_type(jira_type),
            priority=(fields.get("priority") or {}).get("name", "Unknown"),
            labels=fields.get("labels") or [],
            parent=self._to_parent_task(
                parent_issue) if parent_issue else None,
        )

    def _to_parent_task(self, parent_issue: dict) -> Task:
        """The issue above a Codee one, out of the reference JIRA inlined.

        Costs no request: a search response carries the parent's own fields,
        including the type that decides whether this issue is left to the
        parent's run. Its own parent is not resolved — the executor looks one
        level up, and the reference carries no grandparent anyway.
        """
        fields = parent_issue.get("fields", {})
        jira_type = fields.get("issuetype", {}).get("name", "")
        return Task(
            key=parent_issue["key"],
            summary=fields.get("summary", ""),
            status=fields.get("status", {}).get("name", ""),
            work_item_type=jira_type,
            issue_type=self._codee_issue_type(jira_type),
            priority=(fields.get("priority") or {}).get("name", "Unknown"),
            labels=fields.get("labels") or [],
        )

    def changed_tasks(self, since: str) -> list[ChangedTask]:
        """Issues of the project that changed after this time.

        The time goes to JIRA as "minutes ago": JQL reads a date in the time
        zone of the account. Two more minutes cover the seconds that the search
        needs to see a change, and a small difference between the clocks.
        """
        age = datetime.now(timezone.utc) - datetime.fromisoformat(since)
        minutes = max(0, math.ceil(age.total_seconds() / 60)) + 2
        issues = self._search(
            f'project = {_quote_jql(self._project or "")}'
            f' AND updated >= "-{minutes}m" ORDER BY key',
            ["updated", "parent"])
        if not issues:
            self._read_account()
        return [ChangedTask(
            key=issue["key"],
            parent_key=(issue["fields"].get("parent") or {}).get("key", ""),
            updated=_utc(issue["fields"]["updated"])) for issue in issues]

    def read_history(self, key: str, saved: dict[str, str],
                     ) -> tuple[list[str], list[TaskHistory]]:
        """The issue with its subtasks. Only the changed ones are read in full."""
        quoted = _quote_jql(key)
        family = self._search(
            f"key = {quoted} OR parent = {quoted} ORDER BY key", ["updated"])
        if not family:
            self._read_account()
        keys = [issue["key"] for issue in family]
        # JIRA can answer with a different issue: the old key of a moved issue
        # gives the new one, and a number gives the issue with this internal id.
        if key not in keys:
            return [], []
        changed = [issue["key"] for issue in family
                   if saved.get(issue["key"]) != _utc(issue["fields"]["updated"])]
        if changed and not self._account_id:
            self._read_account()
        histories: list[TaskHistory] = []
        for start in range(0, len(changed), HISTORY_PAGE):
            histories += self._read_histories(
                changed[start:start + HISTORY_PAGE])
        return keys, histories

    def _read_histories(self, keys: list[str]) -> list[TaskHistory]:
        quoted = ", ".join(_quote_jql(key) for key in keys)
        issues = self._search(f"key in ({quoted}) ORDER BY key",
                              HISTORY_FIELDS, expand="renderedFields")
        if not issues:
            return []
        changes = self._status_changes([issue["id"] for issue in issues])
        return [self._to_history(issue, changes[issue["id"]])
                for issue in issues]

    def _status_changes(self, issue_ids: list[str]) -> dict[str, list[dict]]:
        """The changelog entries with a new status, oldest first, by issue id."""
        changes: dict[str, list[dict]] = {
            issue_id: [] for issue_id in issue_ids}
        payload = {"issueIdsOrKeys": issue_ids, "fieldIds": ["status"],
                   "maxResults": 1000}
        while True:
            data = self._request("POST", "changelog/bulkfetch", json=payload)
            # The entries of one issue can be on more than one page.
            for log_ in data.get("issueChangeLogs", []):
                changes[log_["issueId"]] += log_["changeHistories"]
            if not data.get("nextPageToken"):
                break
            payload["nextPageToken"] = data["nextPageToken"]
        for entries in changes.values():
            entries.sort(key=lambda entry: (entry["created"], int(entry["id"])))
        return changes

    def _to_history(self, issue: dict, changes: list[dict]) -> TaskHistory:
        fields = issue["fields"]
        parent = fields.get("parent") or {}
        status = fields["status"]["name"]
        # JIRA keeps no entry for the creation. The first status is the one
        # that the first change left.
        steps = [(entry, item) for entry in changes for item in entry["items"]
                 if item["fieldId"] == "status"]
        first_status = steps[0][1]["fromString"] if steps else status
        moves = [TaskMove(_utc(fields["created"]), first_status,
                          *self._author(fields.get("creator")))]
        moves += [TaskMove(_utc(entry["created"]), item["toString"],
                           *self._author(entry.get("author")))
                  for entry, item in steps]
        return TaskHistory(
            key=issue["key"],
            parent_key=parent.get("key", ""),
            parent_title=parent.get("fields", {}).get("summary", ""),
            title=fields["summary"],
            type=fields["issuetype"]["name"],
            status=status,
            updated=_utc(fields["updated"]),
            moves=moves,
            comments=self._comments(issue))

    def _comments(self, issue: dict) -> list[TaskComment]:
        """All comments that each person in JIRA can read, oldest first."""
        found = issue["fields"]["comment"]
        comments = found["comments"]
        rendered = issue["renderedFields"]["comment"]["comments"]
        bodies = {comment["id"]: comment["body"] for comment in rendered}
        # The search gives at most 20 comments of each issue.
        if len(comments) < found["total"]:
            comments = self._read_comments(issue["key"])
            bodies = {comment["id"]: comment["renderedBody"]
                      for comment in comments}
        result = []
        for comment in comments:
            if comment.get("visibility"):
                continue
            summary, body = convert_comment(bodies[comment["id"]])
            author, is_codee = self._author(comment.get("author"))
            result.append(TaskComment(
                id=comment["id"], at=_utc(comment["created"]), author=author,
                is_codee=is_codee, summary=summary, body=body))
        return sorted(result, key=lambda comment: comment.at)

    def _read_comments(self, key: str) -> list[dict]:
        comments: list[dict] = []
        while True:
            data = self._request(
                "GET", f"issue/{quote(key, safe='')}/comment",
                params={"expand": "renderedBody", "orderBy": "created",
                        "maxResults": HISTORY_PAGE, "startAt": len(comments)})
            comments += data["comments"]
            if not data["comments"] or len(comments) >= data["total"]:
                return comments

    def _author(self, account: dict | None) -> tuple[str, bool]:
        """The name of an account, and whether it is the one of the token."""
        account = account or {}
        return (account.get("displayName") or "Unknown",
                account.get("accountId") == self._account_id)

    def _read_account(self) -> None:
        """Ask JIRA whose token this is. A token that is not valid raises.

        The search cannot tell: without a valid token it finds no issue and
        reports no error. So an empty search result also needs this check.
        """
        self._account_id = self._request("GET", "myself")["accountId"]

    def _search(self, jql: str, fields: list[str],
                expand: str = "") -> list[dict]:
        """Every issue that the query finds, from all pages."""
        payload: dict = {"jql": jql, "fields": fields,
                         "maxResults": HISTORY_PAGE}
        if expand:
            payload["expand"] = expand
        issues: list[dict] = []
        while True:
            data = self._request("POST", "search/jql", json=payload)
            issues += data.get("issues", [])
            if not data.get("nextPageToken"):
                return issues
            payload["nextPageToken"] = data["nextPageToken"]

    def _request(self, method: str, path: str, **options) -> dict:
        try:
            resp = requests.request(
                method,
                f"{(self._base_url or '').rstrip('/')}/rest/api/3/{path}",
                auth=(self._user_email, self._api_token),
                headers={"Accept": "application/json"},
                timeout=30,
                **options,
            )
            resp.raise_for_status()
            return resp.json()
        except requests.JSONDecodeError as exc:
            raise TasksProviderError(
                f"JIRA returned something that is not JSON: {exc}") from exc
        except requests.RequestException as exc:
            raise TasksProviderError(_describe_error(exc)) from exc
