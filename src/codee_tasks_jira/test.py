import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests

from codee_main_context.context import (
    Settings, WorkItemMapping, codee_work_items, work_item_mappings)
from codee_tasks_abstract.history import ChangedTask, TaskComment, TaskMove
from codee_tasks_abstract.provider import TasksProviderError
from codee_tasks_jira.provider import JiraTasksProvider


def _work_items(mapping: dict[str, list[str] | str]) -> list[WorkItemMapping]:
    """Settings-page shorthand: a list of types is types, a string is a query."""
    return [
        WorkItemMapping(name=name, query=value) if isinstance(value, str)
        else WorkItemMapping(name=name, types=tuple(value))
        for name, value in mapping.items()
    ]


def _configure(provider: JiraTasksProvider,
               mapping: dict[str, list[str] | str] | None = None,
               ) -> JiraTasksProvider:
    """Give a hand-built provider the work item mapping its __init__ would."""
    work_items = (_work_items(mapping) if mapping is not None
                  else work_item_mappings(Settings()))
    provider._work_items = work_items
    provider._codee_types = codee_work_items(work_items)
    provider._codee_parent_types = frozenset(provider._codee_types)
    provider._task_filter = ""
    return provider


def _issue(key: str = "CORE-1", parent_type: str | None = None) -> dict:
    """One search result, hanging under a parent of ``parent_type`` if given."""
    issue = {"key": key, "fields": {
        "summary": "A task",
        "status": {"name": "Ready"},
        "issuetype": {"name": "Task"},
        "priority": {"name": "High"},
        "labels": [],
    }}
    if parent_type is not None:
        issue["fields"]["parent"] = {
            "key": "CORE-9",
            "fields": {"summary": "A story",
                       "status": {"name": "In Progress"},
                       "issuetype": {"name": parent_type},
                       "labels": ["backend"]},
        }
    return issue


class JiraParentWorkItemTest(unittest.TestCase):
    """Which issues are left to the run of the issue above them."""

    def setUp(self) -> None:
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider))

    def test_a_parent_of_a_mapped_type_is_a_codee_work_item(self) -> None:
        task = self.provider._to_task(_issue(parent_type="Story"))

        self.assertTrue(task.is_parent_codee_work_item)

    def test_a_parent_mapped_to_the_same_work_item_counts_too(self) -> None:
        # Not only the story: a task under a task gets its work from the
        # parent's own run just the same, whichever row selected the parent.
        task = self.provider._to_task(_issue(parent_type="Task"))

        self.assertTrue(task.is_parent_codee_work_item)

    def test_a_parent_no_row_selects_is_not_one(self) -> None:
        # An Epic above a Codee story is nothing Codee polls, so the issue
        # under it is worked on its own.
        task = self.provider._to_task(_issue(parent_type="Epic"))

        self.assertFalse(task.is_parent_codee_work_item)

    def test_the_type_is_matched_however_it_is_cased(self) -> None:
        task = self.provider._to_task(_issue(parent_type="story"))

        self.assertTrue(task.is_parent_codee_work_item)

    def test_an_issue_with_no_parent_is_not(self) -> None:
        task = self.provider._to_task(_issue())

        self.assertFalse(task.is_parent_codee_work_item)

    def test_a_work_item_selected_by_jql_shields_nothing(self) -> None:
        # Nothing in a parent says whether the condition would have claimed it,
        # so a work item written as JQL takes no children out of the poll.
        provider = _configure(JiraTasksProvider.__new__(JiraTasksProvider),
                              {"story": "labels = CodeeStory",
                               "task": ["Task"]})

        task = provider._to_task(_issue(parent_type="Story"))

        self.assertFalse(task.is_parent_codee_work_item)

    def test_the_parent_comes_out_of_the_search_response(self) -> None:
        # Its type is already inlined there, so the answer costs no request.
        with patch("codee_tasks_jira.provider.requests.get") as get:
            task = self.provider._to_task(_issue(parent_type="Story"))

            self.assertTrue(task.is_parent_codee_work_item)
        get.assert_not_called()
        self.assertEqual(task.parent.key, "CORE-9")


def _error(status: int, payload: dict | None = None) -> requests.HTTPError:
    response = Mock(status_code=status, text="")
    response.json.side_effect = (
        ValueError("no body") if payload is None else None)
    response.json.return_value = payload
    return requests.HTTPError(f"{status} Client Error", response=response)


class JiraTasksProviderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider))
        self.provider._base_url = "https://acme.atlassian.net"
        self.provider._user_email = "agent@example.com"
        self.provider._api_token = "token"
        self.provider._project = "CORE"

    def _jql(self, statuses: list[str], name: str = "task") -> str:
        """The query one work item is polled with — there is one per work item."""
        mapping = next(item for item in self.provider._work_items
                       if item.name == name)
        return self.provider._build_jql(mapping, statuses)

    def test_build_jql_uses_requested_statuses(self) -> None:
        jql = self._jql(["Custom Ready", 'Needs "review"'])

        self.assertIn('status in ("Custom Ready", "Needs \\"review\\"")', jql)
        self.assertNotIn("[AI]", jql)

    def test_no_statuses_drops_the_clause_rather_than_emptying_it(self) -> None:
        # `status in ()` is a JQL syntax error; the connection check asks for
        # every issue in the project whatever its status.
        jql = self._jql([])

        self.assertNotIn("status in", jql)
        self.assertIn("project = CORE", jql)

    def test_the_query_does_not_filter_on_an_assignee(self) -> None:
        # Type and status are the handover; who the issue is assigned to is
        # nobody's business but the humans working alongside it.
        jql = self._jql(["Ready"])

        self.assertNotIn("assignee", jql)

    def test_each_work_item_asks_only_for_its_own_issue_types(self) -> None:
        # An issue of a type Codee was never pointed at would otherwise eat one
        # of the 50 rows a page returns — and a story arriving on the task
        # query would be worked by the wrong skills.
        self.assertIn('issuetype in ("Story")', self._jql(["Ready"], "story"))
        self.assertIn('issuetype in ("Task")', self._jql(["Ready"], "task"))

    def test_no_custom_filter_leaves_the_query_as_it_was(self) -> None:
        # The setting is empty for everyone who never opened it, and their
        # query has to be the one they had before it existed.
        jql = self._jql(["Ready"])

        self.assertNotIn("AND (", jql)

    def test_the_custom_filter_is_anded_in_before_the_ordering(self) -> None:
        self.provider._task_filter = 'labels = "codee"'

        jql = self._jql(["Ready"])

        self.assertIn('AND (labels = "codee") ORDER BY', jql)

    def test_the_custom_filter_is_bracketed(self) -> None:
        # Unbracketed, an OR inside it would bind across the project and type
        # clauses and hand back issues Codee does not own.
        self.provider._task_filter = 'labels = "a" OR labels = "b"'

        jql = self._jql(["Ready"])

        self.assertIn('AND (labels = "a" OR labels = "b") ', jql)
        self.assertIn("project = CORE", jql)

    def test_a_remapped_work_item_changes_its_type_clause(self) -> None:
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider),
            {"story": ["Epic"], "task": ["Sub-task"], "bug": ["Bug"]})
        self.provider._project = "CORE"

        self.assertIn('issuetype in ("Epic")', self._jql(["Ready"], "story"))
        self.assertIn('issuetype in ("Bug")', self._jql(["Ready"], "bug"))

    def test_every_type_a_work_item_is_mapped_to_is_asked_for(self) -> None:
        # One Codee work item, several JIRA issue types: a team whose bugs are
        # worked exactly like its tasks maps both to `task` rather than
        # maintaining a second copy of every task skill.
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider),
            {"story": ["Story"], "task": ["Task", "Bug"]})
        self.provider._project = "CORE"

        self.assertIn('issuetype in ("Task", "Bug")', self._jql(["Ready"]))

    def test_a_work_item_with_a_query_is_asked_for_in_its_own_words(self) -> None:
        # The advanced answer: what a `bug` is cannot be said with type names
        # here, so the user says it in JQL instead.
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider),
            {"story": ["Story"], "task": ["Task"],
             "bug": 'issuetype = Bug AND labels = "codee"'})
        self.provider._project = "CORE"

        jql = self._jql(["Ready"], "bug")

        self.assertIn('AND (issuetype = Bug AND labels = "codee") ', jql)
        # Its own condition replaces the type list and nothing else: the
        # project, the statuses the skills asked for and the ordering stay.
        self.assertIn("project = CORE", jql)
        self.assertIn('status in ("Ready")', jql)
        self.assertNotIn("issuetype in", jql)

    def test_a_work_item_query_is_bracketed(self) -> None:
        # Unbracketed, an OR inside it would bind across the project and status
        # clauses and hand back issues Codee does not own.
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider),
            {"story": ["Story"], "task": ["Task"],
             "bug": 'labels = "a" OR labels = "b"'})
        self.provider._project = "CORE"

        self.assertIn('AND (labels = "a" OR labels = "b") ',
                      self._jql(["Ready"], "bug"))


    def test_a_queried_work_item_arrives_under_its_own_name(self) -> None:
        # Nothing in the issue says which condition matched it, so the query
        # that found it is what names it.
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider),
            {"story": ["Story"], "task": ["Task"],
             "bug": 'labels = "codee"'})
        self.provider._base_url = "https://acme.atlassian.net"
        self.provider._user_email = "agent@example.com"
        self.provider._api_token = "token"
        self.provider._project = "CORE"
        empty = Mock(status_code=200)
        empty.json.return_value = {"issues": []}
        found = Mock(status_code=200)
        found.json.return_value = {"issues": [_issue()]}

        with patch("codee_tasks_jira.provider.requests.get",
                   side_effect=[empty, empty, found]):
            tasks = self.provider.get_tasks(["Ready"])

        # CORE-1 is a JIRA "Task", but the bug query is what returned it.
        self.assertEqual([task.issue_type for task in tasks], ["bug"])

    def test_work_items_are_interleaved_rather_than_concatenated(self) -> None:
        # Each query is priority-ordered on its own, and nothing orders them
        # against each other — so a long task backlog must not hold up the
        # stories waiting behind it.
        stories = Mock(status_code=200)
        stories.json.return_value = {"issues": [_issue("CORE-9")]}
        tasks_page = Mock(status_code=200)
        tasks_page.json.return_value = {
            "issues": [_issue("CORE-1"), _issue("CORE-2")]}

        with patch("codee_tasks_jira.provider.requests.get",
                   side_effect=[stories, tasks_page]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks],
                         ["CORE-9", "CORE-1", "CORE-2"])

    def test_a_poll_reads_every_page(self) -> None:
        # A full first page of skipped story children must not hide the task
        # on the next page.
        stories = Mock(status_code=200)
        stories.json.return_value = {"issues": []}
        first = Mock(status_code=200)
        first.json.return_value = {"issues": [_issue("CORE-1")],
                                   "nextPageToken": "page-2"}
        last = Mock(status_code=200)
        last.json.return_value = {"issues": [_issue("CORE-2")], "isLast": True}

        with patch("codee_tasks_jira.provider.requests.get",
                   side_effect=[stories, first, last]) as get:
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks], ["CORE-1", "CORE-2"])
        self.assertEqual(get.call_args.kwargs["params"]["nextPageToken"],
                         "page-2")

    def test_the_connection_check_reads_one_page(self) -> None:
        # Without statuses the query is the whole project.
        page = Mock(status_code=200)
        page.json.return_value = {"issues": [_issue()],
                                  "nextPageToken": "page-2"}

        with patch("codee_tasks_jira.provider.requests.get",
                   return_value=page) as get:
            self.provider.get_tasks([], raise_errors=True)

        self.assertEqual(get.call_count, 2)  # one per work item

    def test_one_failing_work_item_does_not_lose_the_others(self) -> None:
        # A mistyped condition on one work item must not stop the rest being
        # worked: the executor's tick has to survive it.
        rejected = Mock(status_code=400)
        rejected.raise_for_status.side_effect = _error(
            400, {"errorMessages": ["Field 'nope' does not exist."]})
        found = Mock(status_code=200)
        found.json.return_value = {"issues": [_issue()]}

        with patch("codee_tasks_jira.provider.requests.get",
                   side_effect=[rejected, found]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks], ["CORE-1"])


class JiraVerifyConnectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider))
        self.provider._base_url = "https://acme.atlassian.net"
        self.provider._user_email = "agent@example.com"
        self.provider._api_token = "token"
        self.provider._project = "CORE"

    def _verify(self, response) -> tuple[bool, str]:
        with patch("codee_tasks_jira.provider.requests.get",
                   return_value=response):
            return self.provider.verify_connection(["Ready"])

    def test_a_successful_pull_names_the_tasks_it_found(self) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"issues": [_issue()]}

        verified, message = self._verify(response)

        self.assertTrue(verified)
        self.assertIn("CORE-1 A task", message)
        # The queried statuses are noise here: one per issue-triggered skill.
        self.assertNotIn("status", message)

    def test_an_empty_result_still_counts_as_connected(self) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"issues": []}

        verified, message = self._verify(response)

        self.assertTrue(verified)
        self.assertIn("No tasks", message)

    def test_a_rejected_query_reports_what_jira_said(self) -> None:
        # The status alone can't tell a bad token from an unknown project.
        response = Mock(status_code=400)
        response.raise_for_status.side_effect = _error(
            400, {"errorMessages": ["The value 'NOPE' does not exist "
                                    "for the field 'project'."]})

        verified, message = self._verify(response)

        self.assertFalse(verified)
        self.assertIn("HTTP 400", message)
        self.assertIn("does not exist for the field 'project'", message)

    def test_an_unreachable_host_reports_the_transport_error(self) -> None:
        with patch("codee_tasks_jira.provider.requests.get",
                   side_effect=requests.ConnectionError("name resolution failed")):
            verified, message = self.provider.verify_connection(["Ready"])

        self.assertFalse(verified)
        self.assertIn("name resolution failed", message)

    def test_the_polling_path_still_swallows_the_failure(self) -> None:
        # An executor tick must survive what the settings page reports loudly.
        with patch("codee_tasks_jira.provider.requests.get",
                   side_effect=requests.ConnectionError("boom")):
            self.assertEqual(self.provider.get_tasks(["Ready"]), [])


class JiraWorkItemTypesTest(unittest.TestCase):
    CREDENTIALS = {
        "base_url": "https://acme.atlassian.net",
        "account_email": "agent@example.com",
        "api_token": "token",
        "project": "CORE",
    }

    def _provider(self, **overrides) -> JiraTasksProvider:
        return JiraTasksProvider(
            Settings(credentials={"jira": {**self.CREDENTIALS, **overrides}}))

    def test_it_lists_the_types_the_configured_project_defines(self) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"issueTypes": [
            {"name": "Task"}, {"name": "story"}, {"name": "Bug"}]}

        with patch("codee_tasks_jira.provider.requests.get",
                   return_value=response) as get:
            types = self._provider().list_work_item_types()

        # Sorted case-insensitively so the dropdown reads alphabetically.
        self.assertEqual(types, ["Bug", "story", "Task"])
        self.assertIn("/rest/api/3/project/CORE", get.call_args.args[0])

    def test_without_a_project_it_falls_back_to_every_type_on_the_site(self) -> None:
        response = Mock(status_code=200)
        response.json.return_value = [{"name": "Task"}, {"name": "Epic"}]

        with patch("codee_tasks_jira.provider.requests.get",
                   return_value=response) as get:
            types = self._provider(project="").list_work_item_types()

        self.assertEqual(types, ["Epic", "Task"])
        self.assertTrue(get.call_args.args[0].endswith("/rest/api/3/issuetype"))

    def test_a_rejected_request_reports_what_jira_said(self) -> None:
        response = Mock(status_code=404)
        response.raise_for_status.side_effect = _error(
            404, {"errorMessages": ["No project could be found with key 'CORE'."]})

        with patch("codee_tasks_jira.provider.requests.get",
                   return_value=response):
            with self.assertRaises(TasksProviderError) as raised:
                self._provider().list_work_item_types()

        self.assertIn("No project could be found", str(raised.exception))

    def test_the_scope_names_the_project_the_query_is_bound_to(self) -> None:
        # "Why is my type missing" is almost always "it lives in another
        # project", so the count is useless without the project beside it.
        self.assertEqual(self._provider().work_item_types_scope(),
                         "project CORE")

    def test_without_a_project_the_scope_says_so(self) -> None:
        self.assertEqual(self._provider(project="").work_item_types_scope(),
                         "every project on the site")

    def test_it_refuses_before_the_credentials_can_reach_jira(self) -> None:
        with patch("codee_tasks_jira.provider.requests.get") as get:
            with self.assertRaises(TasksProviderError):
                self._provider(api_token="").list_work_item_types()

        get.assert_not_called()


class JiraIssueTypeMappingTest(unittest.TestCase):
    def test_an_issue_arrives_under_the_codee_work_item_it_maps_to(self) -> None:
        # The executor and the skills speak Codee's names, not JIRA's.
        provider = _configure(JiraTasksProvider.__new__(JiraTasksProvider))

        task = provider._to_task(_issue())

        self.assertEqual(task.issue_type, "task")

    def test_a_custom_mapping_is_what_decides_the_name(self) -> None:
        provider = _configure(JiraTasksProvider.__new__(JiraTasksProvider),
                              {"story": ["Story"], "task": ["Sub-task"],
                               "bug": ["Task"]})

        task = provider._to_task(_issue())

        self.assertEqual(task.issue_type, "bug")

    def test_every_type_a_work_item_maps_to_arrives_under_its_name(self) -> None:
        provider = _configure(JiraTasksProvider.__new__(JiraTasksProvider),
                              {"story": ["Story"], "task": ["Sub-task", "Task"]})

        task = provider._to_task(_issue())

        self.assertEqual(task.issue_type, "task")

    def test_an_unmapped_parent_type_passes_through_unchanged(self) -> None:
        # Parents aren't type-filtered by the query, so one Codee was never
        # pointed at still has to be describable.
        provider = _configure(JiraTasksProvider.__new__(JiraTasksProvider),
                              {"story": ["Epic"], "task": ["Task"]})

        task = provider._to_task(_issue(parent_type="Story"))

        self.assertEqual(task.parent.issue_type, "Story")


class JiraDebugLoggingTest(unittest.TestCase):
    """What `codee-start --debug` prints when a poll comes back empty."""

    def setUp(self) -> None:
        self.provider = _configure(
            JiraTasksProvider.__new__(JiraTasksProvider))
        self.provider._base_url = "https://acme.atlassian.net"
        self.provider._user_email = "agent@example.com"
        self.provider._api_token = "token"
        self.provider._project = "CORE"

    def test_the_query_and_its_result_are_logged(self) -> None:
        response = Mock(status_code=200)
        response.json.return_value = {"issues": [_issue()]}

        with self.assertLogs("codee_tasks_jira.provider", "DEBUG") as logs:
            with patch("codee_tasks_jira.provider.requests.get",
                       return_value=response):
                self.provider.get_tasks(["Ready"])

        output = "\n".join(logs.output)
        # One query per work item, each logged under the name it was built for.
        self.assertIn('work item story: project = CORE AND issuetype in ("Story")',
                      output)
        self.assertIn('work item task: project = CORE AND issuetype in ("Task")',
                      output)
        self.assertIn('status in ("Ready")', output)
        # The mapped name, so a status/type that matched no skill is visible.
        self.assertIn("CORE-1 [Ready/task]", output)

    def test_an_empty_result_still_logs_the_query_that_produced_it(self) -> None:
        # The whole point: nothing came back, and the query says why.
        response = Mock(status_code=200)
        response.json.return_value = {"issues": []}

        with self.assertLogs("codee_tasks_jira.provider", "DEBUG") as logs:
            with patch("codee_tasks_jira.provider.requests.get",
                       return_value=response):
                self.provider.get_tasks(["Ready"])

        output = "\n".join(logs.output)
        self.assertIn("JQL for work item task: project = CORE", output)
        self.assertIn("JQL for work item task matched 0 issue(s)", output)

    def test_a_failed_poll_logs_what_jira_said(self) -> None:
        response = Mock(status_code=400)
        response.raise_for_status.side_effect = _error(
            400, {"errorMessages": ["The value 'NOPE' does not exist."]})

        with self.assertLogs("codee_tasks_jira.provider", "ERROR") as logs:
            with patch("codee_tasks_jira.provider.requests.get",
                       return_value=response):
                self.assertEqual(self.provider.get_tasks(["Ready"]), [])

        self.assertIn("does not exist", "\n".join(logs.output))


class JiraMcpServerTest(unittest.TestCase):
    CREDENTIALS = {
        "base_url": "https://acme.atlassian.net",
        "account_email": "agent@example.com",
        "api_token": "token",
        "project": "CORE",
    }

    def _server(self, **overrides):
        credentials = {**self.CREDENTIALS, **overrides}
        settings = Settings(credentials={"jira": credentials})
        return JiraTasksProvider(settings).mcp_server()

    def test_it_describes_mcp_atlassian_with_the_stored_credentials(self) -> None:
        server = self._server()

        self.assertEqual(server.command, "uvx")
        self.assertEqual(server.args, ["mcp-atlassian"])
        self.assertEqual(server.env, {
            "JIRA_URL": "https://acme.atlassian.net",
            "JIRA_USERNAME": "agent@example.com",
            "JIRA_API_TOKEN": "token",
        })

    def test_a_missing_base_url_yields_no_server(self) -> None:
        # The server is a separate process: it can't be asked for the URL later.
        self.assertIsNone(self._server(base_url=""))

    def test_a_missing_token_yields_no_server(self) -> None:
        self.assertIsNone(self._server(api_token=""))

    def test_the_project_key_is_not_required(self) -> None:
        # The agent searches and updates issues, rather than polling one project.
        self.assertIsNotNone(self._server(project=""))

    def test_the_check_steps_create_an_issue_and_close_it_again(self) -> None:
        settings = Settings(credentials={"jira": self.CREDENTIALS})

        steps = JiraTasksProvider(settings).mcp_check_steps("Codee check 1234")

        self.assertEqual(len(steps), 2)
        self.assertIn('project CORE with the summary "Codee check 1234"',
                      steps[0])
        # Nothing depends on the assignee, so the check does not set one.
        self.assertNotIn("assigned to", steps[0])
        self.assertIn("Done or Cancelled", steps[1])

    def test_no_check_steps_without_a_project_to_create_the_issue_in(self) -> None:
        settings = Settings(
            credentials={"jira": {**self.CREDENTIALS, "project": ""}})

        self.assertIsNone(JiraTasksProvider(settings).mcp_check_steps("x"))


class JiraIssueUrlTest(unittest.TestCase):
    """Where a human opens an issue the dashboard is showing a run for."""

    def _provider(self, base_url: str = "https://acme.atlassian.net"):
        return JiraTasksProvider(
            Settings(credentials={"jira": {"base_url": base_url}}))

    def test_an_issue_key_links_to_the_browse_page(self) -> None:
        # Browse resolves a key from any project, which is what the poll spans.
        self.assertEqual(self._provider().task_url("NIM-44025"),
                         "https://acme.atlassian.net/browse/NIM-44025")

    def test_a_trailing_slash_does_not_double_up(self) -> None:
        self.assertEqual(
            self._provider("https://acme.atlassian.net/").task_url("NIM-1"),
            "https://acme.atlassian.net/browse/NIM-1")

    def test_no_base_url_means_no_link(self) -> None:
        self.assertEqual(self._provider("").task_url("NIM-1"), "")

    def test_no_key_means_no_link(self) -> None:
        self.assertEqual(self._provider().task_url(""), "")


class JiraHistoryTest(unittest.TestCase):
    """The history of an issue, read from a small copy of the JIRA API."""

    def setUp(self) -> None:
        self.provider = JiraTasksProvider.__new__(JiraTasksProvider)
        self.provider._base_url = "https://acme.atlassian.net"
        self.provider._user_email = "agent@example.com"
        self.provider._api_token = "token"
        self.provider._project = "DEMO"
        self.jira = _FakeJira()
        request = patch("codee_tasks_jira.provider.requests.request",
                        side_effect=self.jira.request)
        request.start()
        self.addCleanup(request.stop)

    def test_an_issue_that_never_moved_has_only_its_creation(self) -> None:
        self.jira.add("DEMO-1", status="Backlog")

        keys, (task,) = self.provider.read_history("DEMO-1", {})

        self.assertEqual(keys, ["DEMO-1"])
        self.assertEqual(task.title, "Title of DEMO-1")
        self.assertEqual(task.type, "Story")
        self.assertEqual(task.status, "Backlog")
        self.assertEqual(task.updated, "2026-03-01T15:00:00.250000+00:00")
        self.assertEqual(task.moves, [TaskMove(
            "2026-03-01T14:00:00+00:00", "Backlog", "Anna Example", False)])

    def test_the_moves_start_with_the_first_status_and_go_up_in_time(self) -> None:
        self.jira.add("DEMO-1", status="Done", changes=[
            _change(1, "Backlog", "Review", CODEE),
            _change(2, "Review", "Done", ANNA)])

        _, (task,) = self.provider.read_history("DEMO-1", {})

        self.assertEqual(
            [(move.to_status, move.author, move.is_codee)
             for move in task.moves],
            [("Backlog", "Anna Example", False), ("Review", "Codee", True),
             ("Done", "Anna Example", False)])
        self.assertEqual(task.moves[1].at, "2026-03-01T14:01:00.500000+00:00")

    def test_a_deleted_account_is_not_codee(self) -> None:
        change = _change(1, "Backlog", "Done", ANNA)
        del change["author"]
        self.jira.add("DEMO-1", status="Done", changes=[change])

        _, (task,) = self.provider.read_history("DEMO-1", {})

        self.assertEqual((task.moves[1].author, task.moves[1].is_codee),
                         ("Unknown", False))

    def test_a_story_with_many_subtasks_and_moves_is_complete(self) -> None:
        self.jira.add("DEMO-1", status="S1500", changes=[
            _change(n, f"S{n - 1}", f"S{n}", CODEE) for n in range(1, 1501)])
        for n in range(2, 122):
            self.jira.add(f"DEMO-{n}", parent="DEMO-1")

        keys, histories = self.provider.read_history("DEMO-1", {})

        self.assertEqual(len(keys), 121)
        tasks = {task.key: task for task in histories}
        self.assertEqual(set(tasks), set(keys))
        self.assertEqual([move.to_status for move in tasks["DEMO-1"].moves],
                         [f"S{n}" for n in range(1501)])
        self.assertEqual(tasks["DEMO-121"].parent_key, "DEMO-1")
        self.assertEqual(tasks["DEMO-121"].parent_title, "Title of DEMO-1")

    def test_every_comment_is_read_oldest_first(self) -> None:
        self.jira.add("DEMO-1", comments=[
            _comment(n, f"<p>Comment <b>{n}</b></p>") for n in range(150)])
        self.jira.add("DEMO-2", parent="DEMO-1",
                      comments=[_comment(500, "<p>Short</p>", CODEE)])

        _, (story, subtask) = self.provider.read_history("DEMO-1", {})

        self.assertEqual([comment.summary for comment in story.comments],
                         [f"Comment {n}" for n in range(150)])
        self.assertEqual(story.comments[149].body, "Comment **149**")
        self.assertEqual(subtask.comments, [TaskComment(
            "500", "2026-03-01T22:20:00+00:00", "Codee", True,
            "Short", "Short")])

    def test_a_comment_for_a_group_is_left_out(self) -> None:
        secret = _comment(1, "<p>Secret</p>")
        secret["visibility"] = {"type": "role", "value": "Administrators"}
        self.jira.add("DEMO-1", comments=[secret, _comment(2, "<p>Open</p>")])
        # More than 20 comments come from another request.
        self.jira.add("DEMO-2", parent="DEMO-1", comments=[
            secret, *(_comment(n, "<p>Open</p>") for n in range(2, 30))])

        _, histories = self.provider.read_history("DEMO-1", {})

        self.assertEqual([len(task.comments) for task in histories], [1, 28])
        self.assertNotIn("Secret", str(histories))

    def test_only_a_changed_issue_is_read_in_full(self) -> None:
        self.jira.add("DEMO-1")
        self.jira.add("DEMO-2", parent="DEMO-1")
        _, histories = self.provider.read_history("DEMO-1", {})
        saved = {task.key: task.updated for task in histories}
        self.jira.calls.clear()

        self.assertEqual(self.provider.read_history("DEMO-1", saved),
                         (["DEMO-1", "DEMO-2"], []))
        self.assertEqual(self.jira.calls, ["search/jql"])

        saved["DEMO-2"] = "2026-01-01T00:00:00+00:00"
        _, changed = self.provider.read_history("DEMO-1", saved)

        self.assertEqual([task.key for task in changed], ["DEMO-2"])
        # The account was read before the first history.
        self.assertNotIn("myself", self.jira.calls)

    def test_an_unknown_issue_is_empty(self) -> None:
        self.assertEqual(self.provider.read_history("DEMO-9", {}), ([], []))

    def test_an_answer_with_a_different_issue_is_empty(self) -> None:
        # JIRA finds a moved issue by its old key, and any issue by its id.
        self.jira.add("NEW-1")
        self.jira.aliases["DEMO-1"] = "NEW-1"

        self.assertEqual(self.provider.read_history("DEMO-1", {}), ([], []))

    def test_a_token_that_expired_is_not_an_unknown_issue(self) -> None:
        # The search of JIRA answers it with an empty list and status 200.
        self.jira.add("DEMO-1")
        self.provider.read_history("DEMO-1", {})
        self.jira.is_token_valid = False

        with self.assertRaisesRegex(TasksProviderError, "HTTP 401: Client must"):
            self.provider.read_history("DEMO-1", {})
        with self.assertRaisesRegex(TasksProviderError, "HTTP 401: Client must"):
            self.provider.changed_tasks("2026-03-01T12:00:00+00:00")

    def test_changed_tasks_asks_for_a_little_more_time(self) -> None:
        self.jira.add("DEMO-1")
        self.jira.add("DEMO-2", parent="DEMO-1")
        since = datetime.now(timezone.utc) - timedelta(minutes=9, seconds=30)

        changed = self.provider.changed_tasks(since.isoformat())

        self.assertEqual(changed, [
            ChangedTask("DEMO-1", "", "2026-03-01T15:00:00.250000+00:00"),
            ChangedTask("DEMO-2", "DEMO-1",
                        "2026-03-01T15:00:00.250000+00:00")])
        self.assertEqual(self.jira.last_jql, 'project = "DEMO" AND '
                         'updated >= "-12m" ORDER BY key')

    def test_changed_tasks_reads_every_page(self) -> None:
        for n in range(1, 251):
            self.jira.add(f"DEMO-{n}")

        changed = self.provider.changed_tasks("2026-03-01T12:00:00+00:00")

        self.assertEqual(len({task.key for task in changed}), 250)

    def test_a_failure_says_what_jira_said(self) -> None:
        refused = Mock(status_code=429)
        refused.raise_for_status.side_effect = _error(
            429, {"errorMessages": ["Rate limit exceeded."]})
        page = Mock(status_code=200)
        page.json.side_effect = requests.JSONDecodeError("no JSON", "<html>", 0)
        for answer, text in (
                ([refused], "HTTP 429: Rate limit exceeded."),
                ([page], "not JSON"),
                (requests.Timeout("no answer after 30 s"), "no answer")):
            with self.subTest(text), patch(
                    "codee_tasks_jira.provider.requests.request",
                    side_effect=answer) as request:
                with self.assertRaisesRegex(TasksProviderError, text):
                    self.provider.read_history("DEMO-1", {})
                self.assertEqual(request.call_args.kwargs["timeout"], 30)


ANNA = {"accountId": "anna", "displayName": "Anna Example"}
CODEE = {"accountId": "codee", "displayName": "Codee"}
CREATED = datetime(2026, 3, 1, 14, tzinfo=timezone.utc)


def _change(minute: int, old: str, new: str, author: dict) -> dict:
    """One entry of the bulk changelog. Its time is in milliseconds."""
    at = CREATED + timedelta(minutes=minute, milliseconds=500)
    return {"id": str(minute), "author": author,
            "created": round(at.timestamp() * 1000),
            "items": [{"fieldId": "status", "fromString": old,
                       "toString": new}]}


def _comment(minute: int, html: str, author: dict = ANNA) -> dict:
    at = CREATED + timedelta(minutes=minute)
    return {"id": str(minute), "author": author, "html": html,
            "created": at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")}


class _FakeJira:
    """Answers as JIRA does, with its page sizes and its order."""

    def __init__(self) -> None:
        self.issues: dict[str, dict] = {}
        self.changes: dict[str, list[dict]] = {}
        self.comments: dict[str, list[dict]] = {}
        self.aliases: dict[str, str] = {}
        self.is_token_valid = True
        self.calls: list[str] = []
        self.last_jql = ""

    def add(self, key: str, status: str = "Ready", parent: str = "",
            changes: list[dict] | None = None,
            comments: list[dict] | None = None) -> None:
        issue_id = str(1000 + len(self.issues))
        self.issues[key] = {"id": issue_id, "key": key, "fields": {
            "summary": f"Title of {key}",
            "issuetype": {"name": "Sub-task" if parent else "Story"},
            "status": {"name": status},
            "created": "2026-03-01T09:00:00.000-0500",
            "updated": "2026-03-01T10:00:00.250-0500",
            "creator": ANNA}}
        if parent:
            self.issues[key]["fields"]["parent"] = {
                "key": parent, "fields": {"summary": f"Title of {parent}"}}
        self.changes[issue_id] = changes or []
        self.comments[key] = comments or []

    def request(self, method: str, url: str, **options) -> Mock:
        path = url.removeprefix("https://acme.atlassian.net/rest/api/3/")
        self.calls.append(path)
        if not self.is_token_valid and path != "search/jql":
            response = Mock(status_code=401,
                            text="Client must be authenticated.")
            response.json.side_effect = ValueError("no JSON")
            response.raise_for_status.side_effect = requests.HTTPError(
                "401", response=response)
            return response
        if (method, path) == ("POST", "search/jql"):
            answer = self._search(options["json"])
        elif (method, path) == ("POST", "changelog/bulkfetch"):
            answer = self._changelog(options["json"])
        elif (method, path) == ("GET", "myself"):
            answer = CODEE
        else:
            answer = self._comment_page(path.split("/")[1], options["params"])
        response = Mock(status_code=200)
        response.json.return_value = answer
        return response

    def _search(self, payload: dict) -> dict:
        self.last_jql = payload["jql"]
        if not self.is_token_valid:
            return {"issues": [], "isLast": True}
        issues = list(self.issues.values())
        if not payload["jql"].startswith("project"):
            asked = {self.aliases.get(key, key)
                     for key in re.findall(r'"([^"]+)"', payload["jql"])}
            with_subtasks = " OR parent = " in payload["jql"]
            issues = [issue for issue in issues if issue["key"] in asked
                      or with_subtasks and issue["fields"].get(
                          "parent", {}).get("key") in asked]
        found, token = self._page(issues, payload, 100)
        if payload.get("expand") == "renderedFields":
            found = [self._with_comments(issue) for issue in found]
        return {"issues": found, **token}

    def _with_comments(self, issue: dict) -> dict:
        comments = self.comments[issue["key"]]
        # The search gives at most 20 comments.
        shown = comments[:20]
        return {**issue,
                "fields": {**issue["fields"], "comment": {
                    "total": len(comments), "comments": shown}},
                "renderedFields": {"comment": {"comments": [
                    {"id": comment["id"], "body": comment["html"]}
                    for comment in shown]}}}

    def _changelog(self, payload: dict) -> dict:
        # The newest change comes first, and a page can end inside an issue.
        rows = [(issue_id, change) for issue_id in payload["issueIdsOrKeys"]
                for change in reversed(self.changes[issue_id])]
        found, token = self._page(rows, payload, 1000)
        return {"issueChangeLogs": [
            {"issueId": issue_id, "changeHistories": [change]}
            for issue_id, change in found], **token}

    def _comment_page(self, key: str, params: dict) -> dict:
        start = params["startAt"]
        comments = self.comments[key]
        return {"total": len(comments), "comments": [
            {**comment, "renderedBody": comment["html"]}
            for comment in comments[start:start + min(
                params["maxResults"], 100)]]}

    @staticmethod
    def _page(rows: list, payload: dict, limit: int) -> tuple[list, dict]:
        start = int(payload.get("nextPageToken", 0))
        end = start + min(payload["maxResults"], limit)
        token = {"nextPageToken": str(end)} if end < len(rows) else {}
        return rows[start:end], token


def main():
    print("OK")


if __name__ == "__main__":
    unittest.main()
