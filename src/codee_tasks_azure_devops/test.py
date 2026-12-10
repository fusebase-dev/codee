import re
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from codee_database import oauth_tokens
from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext, Settings, TasksProvider

from codee_tasks_azure_devops import oauth
from codee_tasks_azure_devops.oauth import (
    AzureDevOpsAuth, AzureDevOpsAuthError, OAuthConfig, is_expired)
from codee_tasks_abstract.history import ChangedTask, TaskComment, TaskMove
from codee_tasks_abstract.provider import TasksProviderError
from codee_tasks_azure_devops.provider import AzureDevOpsTasksProvider


def _config(**overrides) -> OAuthConfig:
    values = {
        "organization_url": "https://dev.azure.com/acme",
        "tenant_id": "tenant-1",
        "client_id": "client-1",
        "client_secret": "secret-1",
    }
    values.update(overrides)
    return OAuthConfig(**values)


def _response(payload: dict, status_code: int = 200) -> Mock:
    response = Mock()
    response.status_code = status_code
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


def _iso(offset: timedelta) -> str:
    return (datetime.now(timezone.utc) + offset).isoformat()


def _settings(**credentials) -> Settings:
    return Settings(tasks_provider=TasksProvider.AZURE_DEVOPS,
                    credentials={"azure_devops": credentials})


def _wiql_results(*id_lists: list[int]) -> list[Mock]:
    """One WIQL response per Codee work item, in the order they are polled.

    The poll issues a query per work item — story first, then task, then
    anything the installation added — so a test says what each of them found.
    """
    return [_response({"workItems": [{"id": item_id} for item_id in ids]})
            for ids in id_lists]


def _wiql(provider: AzureDevOpsTasksProvider, statuses: list[str],
          name: str = "task") -> str:
    """The query one work item is polled with — there is one per work item."""
    mapping = next(item for item in provider._work_items if item.name == name)
    return provider._build_wiql(mapping, statuses)


class OAuthConfigTest(unittest.TestCase):
    def test_from_settings_reads_provider_credentials(self) -> None:
        settings = _settings(organization_url="https://dev.azure.com/acme/",
                             client_id="client-1",
                             client_secret="secret-1")

        config = OAuthConfig.from_settings(settings)

        # The trailing slash would otherwise double up in every API URL.
        self.assertEqual(config.organization_url, "https://dev.azure.com/acme")
        self.assertTrue(config.is_complete())

    def test_a_leftover_project_credential_is_ignored(self) -> None:
        # Settings written when a project field still existed must not keep the
        # queries narrowed to it; there is nothing left that reads the key.
        config = OAuthConfig.from_settings(
            _settings(organization_url="https://dev.azure.com/acme",
                      project="Core", client_id="c", client_secret="s"))

        self.assertTrue(config.is_complete())
        self.assertNotIn("Core", str(config))

    def test_is_incomplete_without_a_secret(self) -> None:
        self.assertFalse(_config(client_secret="").is_complete())

    def test_missing_tenant_falls_back_to_any_work_directory(self) -> None:
        config = _config(tenant_id="")
        self.assertIn("/organizations/", config.authorize_endpoint)

    def test_the_organization_name_comes_out_of_either_url_form(self) -> None:
        # Both name `acme`; which one the user typed shouldn't matter.
        self.assertEqual(
            _config(organization_url="https://dev.azure.com/acme").organization,
            "acme")
        self.assertEqual(
            _config(organization_url="https://acme.visualstudio.com").organization,
            "acme")

    def test_no_organization_url_names_no_organization(self) -> None:
        self.assertEqual(_config(organization_url="").organization, "")


class AuthorizationUrlTest(unittest.TestCase):
    def test_url_carries_pkce_challenge_and_read_scope(self) -> None:
        verifier = "verifier-value"

        url = oauth.build_authorization_url(
            _config(), "http://localhost:8501/cb", "state-1", verifier)

        self.assertIn("login.microsoftonline.com/tenant-1/oauth2/v2.0/authorize", url)
        self.assertIn(f"code_challenge={oauth.code_challenge_for(verifier)}", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("offline_access", url)
        self.assertIn(oauth.AZURE_DEVOPS_RESOURCE_ID, url)
        # The verifier itself must never leave the backend.
        self.assertNotIn(verifier, url)

    def test_code_challenge_is_unpadded_url_safe_base64(self) -> None:
        challenge = oauth.code_challenge_for("verifier-value")
        self.assertNotIn("=", challenge)
        self.assertNotIn("+", challenge)
        self.assertNotIn("/", challenge)


class TokenExchangeTest(unittest.TestCase):
    def test_exchange_converts_expires_in_to_an_absolute_deadline(self) -> None:
        with patch.object(oauth.requests, "post",
                          return_value=_response({"access_token": "at", "refresh_token": "rt",
                                                  "expires_in": 3599})) as post:
            tokens = oauth.exchange_code(
                _config(), "http://localhost:8501/cb", "code-1", "verifier-1")

        sent = post.call_args.kwargs["data"]
        self.assertEqual(sent["grant_type"], "authorization_code")
        self.assertEqual(sent["code_verifier"], "verifier-1")
        self.assertEqual(sent["client_secret"], "secret-1")
        self.assertEqual(tokens["refresh_token"], "rt")
        deadline = datetime.fromisoformat(tokens["expires_at"])
        self.assertGreater(deadline, datetime.now(timezone.utc))

    def test_error_response_raises_with_the_first_description_line(self) -> None:
        payload = {"error": "invalid_client",
                   "error_description": "AADSTS7000215: Invalid client secret.\r\n"
                                        "Trace ID: abc\r\nCorrelation ID: def"}
        with patch.object(oauth.requests, "post",
                          return_value=_response(payload, status_code=401)):
            with self.assertRaises(AzureDevOpsAuthError) as raised:
                oauth.exchange_code(_config(), "http://cb", "code", "verifier")

        self.assertEqual(str(raised.exception),
                         "AADSTS7000215: Invalid client secret.")
        # Fixable in Settings; the refresh token is still good.
        self.assertFalse(raised.exception.terminal)

    def test_revoked_grant_is_terminal(self) -> None:
        payload = {"error": "invalid_grant",
                   "error_description": "AADSTS700082: The refresh token has expired."}
        with patch.object(oauth.requests, "post",
                          return_value=_response(payload, status_code=400)):
            with self.assertRaises(AzureDevOpsAuthError) as raised:
                oauth.refresh_access_token(_config(), "rt")

        self.assertTrue(raised.exception.terminal)

    def test_entra_outage_is_not_terminal(self) -> None:
        for status_code in (500, 503, 429):
            with self.subTest(status_code=status_code):
                with patch.object(oauth.requests, "post",
                                  return_value=_response({}, status_code=status_code)):
                    with self.assertRaises(AzureDevOpsAuthError) as raised:
                        oauth.refresh_access_token(_config(), "rt")

                self.assertFalse(raised.exception.terminal)

    def test_unreachable_entra_is_not_terminal(self) -> None:
        with patch.object(oauth.requests, "post",
                          side_effect=oauth.requests.ConnectionError("no route to host")):
            with self.assertRaises(AzureDevOpsAuthError) as raised:
                oauth.refresh_access_token(_config(), "rt")

        self.assertFalse(raised.exception.terminal)


class ExpiryTest(unittest.TestCase):
    def test_token_inside_the_safety_margin_counts_as_expired(self) -> None:
        self.assertTrue(is_expired(_iso(timedelta(seconds=30))))

    def test_token_with_time_to_spare_is_not_expired(self) -> None:
        self.assertFalse(is_expired(_iso(timedelta(minutes=30))))

    def test_unusable_expiry_forces_a_refresh(self) -> None:
        self.assertTrue(is_expired(None))
        self.assertTrue(is_expired("not-a-timestamp"))

    def test_naive_timestamp_is_read_as_utc(self) -> None:
        naive = (datetime.now(timezone.utc)
                 + timedelta(minutes=30)).replace(tzinfo=None).isoformat()
        self.assertFalse(is_expired(naive))


class AuthTokenLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))
        self.auth = AzureDevOpsAuth(_config(), self.context)

    def _store(self, expires_at: str, refresh_token: str | None = "rt") -> None:
        oauth_tokens.save_tokens(
            oauth.PROVIDER, access_token="at", refresh_token=refresh_token,
            expires_at=expires_at, account="dev@acme.com",
            main_context=self.context)

    def test_unconnected_provider_reports_no_connection(self) -> None:
        self.assertFalse(self.auth.is_connected())
        with self.assertRaises(AzureDevOpsAuthError):
            self.auth.access_token()

    def test_valid_token_is_returned_without_calling_entra(self) -> None:
        self._store(_iso(timedelta(minutes=30)))

        with patch.object(oauth, "refresh_access_token") as refresh:
            self.assertEqual(self.auth.access_token(), "at")

        refresh.assert_not_called()

    def test_expired_token_is_refreshed_and_persisted(self) -> None:
        self._store(_iso(timedelta(seconds=-10)))
        fresh = {"access_token": "at2", "refresh_token": "rt2",
                 "expires_at": _iso(timedelta(hours=1)), "scope": oauth.SCOPE}

        with patch.object(oauth, "refresh_access_token", return_value=fresh) as refresh:
            self.assertEqual(self.auth.access_token(), "at2")

        refresh.assert_called_once()
        stored = self.auth.connection()
        self.assertEqual(stored["access_token"], "at2")
        self.assertEqual(stored["refresh_token"], "rt2")
        # The account label survives a refresh; Entra doesn't resend it.
        self.assertEqual(stored["account"], "dev@acme.com")

    def test_refresh_without_a_new_refresh_token_keeps_the_old_one(self) -> None:
        self._store(_iso(timedelta(seconds=-10)))
        fresh = {"access_token": "at2", "refresh_token": None,
                 "expires_at": _iso(timedelta(hours=1))}

        with patch.object(oauth, "refresh_access_token", return_value=fresh):
            self.auth.access_token()

        self.assertEqual(self.auth.connection()["refresh_token"], "rt")

    def test_rejected_refresh_token_drops_the_connection(self) -> None:
        self._store(_iso(timedelta(seconds=-10)))

        with patch.object(oauth, "refresh_access_token",
                          side_effect=AzureDevOpsAuthError("invalid_grant",
                                                           terminal=True)):
            with self.assertRaises(AzureDevOpsAuthError):
                self.auth.access_token()

        # Left connected, every poll would retry a token Entra will never accept.
        self.assertFalse(self.auth.is_connected())

    def test_transient_refresh_failure_keeps_the_connection(self) -> None:
        # An Entra outage or a dropped network must not cost a manual reconsent.
        self._store(_iso(timedelta(seconds=-10)))

        with patch.object(oauth, "refresh_access_token",
                          side_effect=AzureDevOpsAuthError("Could not reach Entra ID")):
            with self.assertRaises(AzureDevOpsAuthError):
                self.auth.access_token()

        self.assertTrue(self.auth.is_connected())
        self.assertEqual(self.auth.connection()["refresh_token"], "rt")

    def test_connection_survives_a_transient_failure_and_recovers(self) -> None:
        self._store(_iso(timedelta(seconds=-10)))
        fresh = {"access_token": "at2", "refresh_token": "rt2",
                 "expires_at": _iso(timedelta(hours=1))}

        with patch.object(oauth, "refresh_access_token",
                          side_effect=[AzureDevOpsAuthError("Entra ID is down"), fresh]):
            with self.assertRaises(AzureDevOpsAuthError):
                self.auth.access_token()
            self.assertEqual(self.auth.access_token(), "at2")

    def test_expired_token_without_a_refresh_token_drops_the_connection(self) -> None:
        self._store(_iso(timedelta(seconds=-10)), refresh_token=None)

        with self.assertRaises(AzureDevOpsAuthError):
            self.auth.access_token()

        self.assertFalse(self.auth.is_connected())


class PendingAuthorizationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))

    def test_pending_state_round_trips_once(self) -> None:
        oauth_tokens.create_pending(
            oauth.PROVIDER, "state-1", "verifier-1", "http://localhost:8501/cb",
            main_context=self.context)

        first = oauth_tokens.consume_pending(
            oauth.PROVIDER, "state-1", main_context=self.context)
        replayed = oauth_tokens.consume_pending(
            oauth.PROVIDER, "state-1", main_context=self.context)

        self.assertEqual(first["code_verifier"], "verifier-1")
        self.assertEqual(first["redirect_uri"], "http://localhost:8501/cb")
        self.assertIsNone(replayed)

    def test_unknown_state_is_rejected(self) -> None:
        self.assertIsNone(oauth_tokens.consume_pending(
            oauth.PROVIDER, "forged-state", main_context=self.context))

    def test_expired_pending_row_is_rejected(self) -> None:
        oauth_tokens.create_pending(
            oauth.PROVIDER, "state-1", "verifier-1", "http://cb",
            main_context=self.context)
        stale = (datetime.now(timezone.utc)
                 - oauth_tokens.PENDING_TTL - timedelta(minutes=1)).isoformat()
        with closing(get_db_connection(self.context)) as conn, conn:
            conn.execute("UPDATE oauth_pending SET created_at = ?", (stale,))

        self.assertIsNone(oauth_tokens.consume_pending(
            oauth.PROVIDER, "state-1", main_context=self.context))


class TasksProviderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))
        self.provider = AzureDevOpsTasksProvider(
            _settings(organization_url="https://dev.azure.com/acme",
                      client_id="client-1",
                      client_secret="secret-1"),
            self.context)

    def _connect(self) -> None:
        oauth_tokens.save_tokens(
            oauth.PROVIDER, access_token="at", refresh_token="rt",
            expires_at=_iso(timedelta(hours=1)), account="dev@acme.com",
            main_context=self.context)

    def test_wiql_quotes_statuses_and_orders_by_priority(self) -> None:
        wiql = _wiql(self.provider, ["Ready", "Bob's queue"])

        self.assertIn("[System.State] IN ('Ready', 'Bob''s queue')", wiql)
        self.assertIn("ORDER BY [Microsoft.VSTS.Common.Priority] ASC", wiql)

    def test_the_query_does_not_filter_on_an_assignee(self) -> None:
        # Type and state are the handover; who the work item is assigned
        # to is nobody's business but the humans working alongside it.
        wiql = _wiql(self.provider, ["Ready"])

        self.assertNotIn("System.AssignedTo", wiql)
        self.assertNotIn("@Me", wiql)

    def test_each_work_item_asks_only_for_its_own_types(self) -> None:
        # A story arriving on the task query would be worked by the wrong
        # skills, and the type it came back as could not say otherwise.
        self.assertIn("[System.WorkItemType] IN ('User Story')",
                      _wiql(self.provider, ["Ready"], "story"))
        self.assertIn("[System.WorkItemType] IN ('Task')",
                      _wiql(self.provider, ["Ready"], "task"))

    def test_wiql_follows_a_remapped_work_item(self) -> None:
        # An organization on the Scrum process calls its backlog something
        # else, and the query has to follow rather than come back empty.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_types = {"azure_devops": {
            "story": "Product Backlog Item", "task": "Task", "bug": "Bug"}}
        provider = AzureDevOpsTasksProvider(settings, self.context)

        self.assertIn("[System.WorkItemType] IN ('Product Backlog Item')",
                      _wiql(provider, ["Ready"], "story"))
        self.assertIn("[System.WorkItemType] IN ('Bug')",
                      _wiql(provider, ["Ready"], "bug"))

    def test_wiql_asks_for_every_type_a_work_item_is_mapped_to(self) -> None:
        # One Codee work item, several backend types: a team whose bugs are
        # worked exactly like its tasks maps both to `task` rather than
        # maintaining a second copy of every task skill.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_types = {"azure_devops": {
            "story": ["User Story", "Feature"], "task": ["Task", "Bug"]}}
        provider = AzureDevOpsTasksProvider(settings, self.context)

        self.assertIn("[System.WorkItemType] IN ('User Story', 'Feature')",
                      _wiql(provider, ["Ready"], "story"))
        self.assertIn("[System.WorkItemType] IN ('Task', 'Bug')",
                      _wiql(provider, ["Ready"], "task"))

    def test_a_second_mapped_type_arrives_as_the_same_work_item(self) -> None:
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_types = {"azure_devops": {
            "story": ["User Story"], "task": ["Task", "Bug"]}}
        provider = AzureDevOpsTasksProvider(settings, self.context)
        self._connect()
        items = _response({"value": [
            {"id": 41, "fields": {"System.Title": "A bug",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Bug"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([], [41]), items]):
            tasks = provider.get_tasks(["Ready"])

        self.assertEqual(tasks[0].issue_type, "task")

    def test_a_child_of_any_mapped_type_is_flagged(self) -> None:
        # Every type a row names is polled in its own right, so a child of any
        # of them is left to the run the parent gets.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_types = {"azure_devops": {
            "story": ["User Story", "Feature"], "task": ["Task"]}}
        self.provider = AzureDevOpsTasksProvider(settings, self.context)
        self._connect()

        tasks = self._tasks_with_parent_type("Feature")

        self.assertTrue(tasks[0].is_parent_codee_work_item)

    def test_a_work_item_with_a_query_is_asked_for_in_its_own_words(self) -> None:
        # The advanced answer: what a `bug` is cannot be said with type names
        # here, so the user says it in WIQL instead.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_queries = {"azure_devops": {
            "bug": "[System.WorkItemType] = 'Bug' "
                   "AND [System.Tags] CONTAINS 'codee'"}}
        provider = AzureDevOpsTasksProvider(settings, self.context)

        wiql = _wiql(provider, ["Ready"], "bug")

        self.assertIn("([System.WorkItemType] = 'Bug' "
                      "AND [System.Tags] CONTAINS 'codee')", wiql)
        # Its own condition replaces the type list and nothing else: the states
        # the skills asked for and the ordering stay.
        self.assertIn("[System.State] IN ('Ready')", wiql)
        self.assertNotIn("[System.WorkItemType] IN", wiql)

    def test_a_work_item_query_is_bracketed(self) -> None:
        # Unbracketed, an OR inside it would bind across the state clause and
        # hand back items Codee does not own.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_queries = {"azure_devops": {
            "bug": "[System.Tags] CONTAINS 'a' OR [System.Tags] CONTAINS 'b'"}}
        provider = AzureDevOpsTasksProvider(settings, self.context)

        self.assertIn(
            "([System.Tags] CONTAINS 'a' OR [System.Tags] CONTAINS 'b')",
            _wiql(provider, ["Ready"], "bug"))

    def test_a_queried_work_item_arrives_under_its_own_name(self) -> None:
        # Nothing in the item says which condition matched it, so the query
        # that found it is what names it.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_queries = {"azure_devops": {
            "bug": "[System.Tags] CONTAINS 'codee'"}}
        provider = AzureDevOpsTasksProvider(settings, self.context)
        self._connect()
        items = _response({"value": [
            {"id": 51, "fields": {"System.Title": "A defect",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Issue"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([], [], [51]), items]):
            tasks = provider.get_tasks(["Ready"])

        self.assertEqual(tasks[0].issue_type, "bug")

    def _queried_story_provider(self) -> None:
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_queries = {"azure_devops": {
            "story": "[System.Tags] CONTAINS 'codee-story'"}}
        self.provider = AzureDevOpsTasksProvider(settings, self.context)
        self._connect()

    def test_a_work_item_selected_by_wiql_shields_nothing(self) -> None:
        # Nothing in a parent says whether the condition would have claimed it,
        # so a work item written as WIQL takes no child out of the poll. Only
        # the types a row names do that.
        self._queried_story_provider()

        tasks = self._tasks_with_parent_type("Feature")

        self.assertFalse(tasks[0].is_parent_codee_work_item)

    def test_nothing_extra_is_asked_about_the_parents(self) -> None:
        # A parent's own type comes back with it, so the answer costs no
        # request of its own: one query per work item, the batch read of what
        # they found, and one more for their parents.
        self._connect()

        tasks = self._tasks_with_parent_type("User Story")

        self.assertTrue(tasks[0].is_parent_codee_work_item)
        self.assertEqual(self.post.call_count, 4)

    def test_work_items_are_interleaved_rather_than_concatenated(self) -> None:
        # Each query is priority-ordered on its own, and nothing orders them
        # against each other — so a long task backlog must not hold up the
        # stories waiting behind it.
        self._connect()
        items = _response({"value": [
            {"id": item_id, "fields": {"System.Title": f"Item {item_id}",
                                       "System.State": "Ready",
                                       "System.WorkItemType": "Task"}}
            for item_id in (61, 62, 63, 71)
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([71], [61, 62, 63]), items]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks], ["71", "61", "62", "63"])

    def test_an_item_two_queries_both_found_is_reported_once(self) -> None:
        # Two conditions can overlap, and the first work item to claim an item
        # is the one whose skills should work it.
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.work_item_queries = {"azure_devops": {
            "bug": "[System.Tags] CONTAINS 'codee'"}}
        provider = AzureDevOpsTasksProvider(settings, self.context)
        self._connect()
        items = _response({"value": [
            {"id": 81, "fields": {"System.Title": "Both",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([], [81], [81]), items]) as post:
            tasks = provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks], ["81"])
        self.assertEqual(tasks[0].issue_type, "task")
        # And it takes one place in the batch read, not two.
        self.assertEqual(post.call_args_list[-1].kwargs["json"]["ids"], [81])

    def test_one_failing_work_item_does_not_lose_the_others(self) -> None:
        # A mistyped condition on one work item must not stop the rest being
        # worked: the executor's tick has to survive it.
        self._connect()
        items = _response({"value": [
            {"id": 91, "fields": {"System.Title": "Still here",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task"}},
        ]})
        rejected = Mock(status_code=400, text="")
        rejected.json.return_value = {"message": "TF51005: no such field."}
        rejected.raise_for_status.side_effect = requests.HTTPError(
            "400 Client Error", response=rejected)

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[rejected, *_wiql_results([91]), items]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks], ["91"])

    def test_no_custom_filter_leaves_the_query_as_it_was(self) -> None:
        # The setting is empty for everyone who never opened it, and their
        # query has to be the one they had before it existed.
        wiql = _wiql(self.provider, ["Ready"])

        self.assertNotIn("AND (", wiql)

    def test_the_custom_filter_is_anded_in_before_the_ordering(self) -> None:
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.task_filters = {
            "azure_devops": "[System.Tags] CONTAINS 'codee'"}
        provider = AzureDevOpsTasksProvider(settings, self.context)

        wiql = _wiql(provider, ["Ready"])

        self.assertIn("AND ([System.Tags] CONTAINS 'codee') ORDER BY", wiql)

    def test_wiql_names_no_project_at_all(self) -> None:
        wiql = _wiql(self.provider, ["Ready"])

        self.assertNotIn("System.TeamProject", wiql)
        # @project would need a project in the route, which there isn't.
        self.assertNotIn("@project", wiql)

    def test_the_query_is_organization_scoped(self) -> None:
        self._connect()
        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=_wiql_results([], [])) as post:
            self.provider.get_tasks(["Ready"])

        self.assertEqual(post.call_args.args[0],
                         "https://dev.azure.com/acme/_apis/wit/wiql")

    def test_describe_says_the_query_covers_all_projects(self) -> None:
        self.assertIn("all projects", self.provider.describe())

    def test_not_configured_until_oauth_completes(self) -> None:
        self.assertFalse(self.provider.is_configured())
        self._connect()
        self.assertTrue(self.provider.is_configured())

    def test_no_statuses_means_no_requests(self) -> None:
        self._connect()
        with patch.object(oauth.requests, "post") as post:
            self.assertEqual(self.provider.get_tasks([]), [])
        post.assert_not_called()

    def test_get_tasks_maps_fields_and_keeps_the_query_order(self) -> None:
        self._connect()
        # Deliberately out of order: the batch endpoint doesn't preserve WIQL order.
        items = _response({"value": [
            {"id": 12, "fields": {"System.Title": "Second",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task",
                                  "Microsoft.VSTS.Common.Priority": 2,
                                  "System.Tags": "ai; backend"}},
            {"id": 11, "fields": {"System.Title": "First",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task",
                                  "Microsoft.VSTS.Common.Priority": 1,
                                  "System.Parent": 9}},
        ]})
        parents = _response({"value": [
            {"id": 9, "fields": {"System.Title": "Story",
                                 "System.State": "Active",
                                 "System.WorkItemType": "Epic",
                                 "System.Tags": "epic"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([], [11, 12]), items, parents]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual([task.key for task in tasks], ["11", "12"])
        self.assertEqual(tasks[0].summary, "First")
        self.assertEqual(tasks[0].priority, "Highest")
        self.assertEqual(tasks[0].issue_type, "task")
        self.assertEqual(tasks[0].parent.key, "9")
        self.assertEqual(tasks[0].parent.labels, ["epic"])
        # A parent outside the mapped types keeps whatever Azure DevOps calls it.
        self.assertEqual(tasks[0].parent.issue_type, "Epic")
        self.assertEqual(tasks[1].labels, ["ai", "backend"])
        self.assertEqual(tasks[1].priority, "High")

    def test_the_mapped_story_type_arrives_as_the_story_work_item(self) -> None:
        self._connect()
        items = _response({"value": [
            {"id": 21, "fields": {"System.Title": "A story",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "User Story"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([21], []), items]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertEqual(tasks[0].issue_type, "story")

    def test_a_child_of_a_mapped_parent_type_is_flagged(self) -> None:
        self._connect()
        tasks = self._tasks_with_parent_type("User Story")

        self.assertTrue(tasks[0].is_parent_codee_work_item)

    def test_a_child_of_a_mapped_task_type_is_flagged_too(self) -> None:
        # The rule is not about stories: a Task under a Task is worked inside
        # the parent's own run just the same.
        self._connect()

        tasks = self._tasks_with_parent_type("Task")

        self.assertTrue(tasks[0].is_parent_codee_work_item)

    def test_a_child_of_an_unmapped_parent_type_is_not_flagged(self) -> None:
        self._connect()
        # "Story" is not a type this installation pointed a work item at, and
        # the accidental collision with the Codee name must not read as one.
        tasks = self._tasks_with_parent_type("Story")

        self.assertEqual(tasks[0].parent.issue_type, "Story")
        self.assertFalse(tasks[0].is_parent_codee_work_item)

    def test_a_task_without_a_parent_is_not_flagged(self) -> None:
        self._connect()
        items = _response({"value": [
            {"id": 31, "fields": {"System.Title": "Orphan",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([], [31]), items]):
            tasks = self.provider.get_tasks(["Ready"])

        self.assertFalse(tasks[0].is_parent_codee_work_item)

    def _tasks_with_parent_type(self, parent_type: str,
                                story_ids: list[int] | None = None) -> list:
        """One task under one parent, as a poll returns it.

        The mock it ran against is left on ``self.post``, for the tests that
        care what answering the parent cost.
        """
        items = _response({"value": [
            {"id": 31, "fields": {"System.Title": "A child",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task",
                                  "System.Parent": 30}},
        ]})
        parents = _response({"value": [
            {"id": 30, "fields": {"System.Title": "The parent",
                                  "System.State": "Active",
                                  "System.WorkItemType": parent_type}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results(story_ids or [], [31]),
                                items, parents]) as post:
            self.post = post
            return self.provider.get_tasks(["Ready"])

    def test_empty_result_skips_the_batch_call(self) -> None:
        self._connect()
        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=_wiql_results([], [])) as post:
            self.assertEqual(self.provider.get_tasks(["Ready"]), [])
        # One query per work item and nothing else: there is nothing to batch.
        self.assertEqual(post.call_count, 2)

    def test_expired_authorization_yields_no_tasks_instead_of_raising(self) -> None:
        # A polling executor must survive a revoked authorization.
        with patch("codee_tasks_azure_devops.provider.requests.post") as post:
            self.assertEqual(self.provider.get_tasks(["Ready"]), [])
        post.assert_not_called()


    # The settings page pulls for real and reports the failure instead of
    # hiding it, which is what makes a "Verify connection" answer worth trusting.

    def test_no_statuses_drops_the_state_clause_rather_than_emptying_it(self) -> None:
        # `IN ()` is not valid WIQL, and a check run before any issue-triggered
        # skill exists still has to reach Azure DevOps.
        wiql = _wiql(self.provider, [])

        self.assertNotIn("[System.State] IN", wiql)
        self.assertIn("[System.WorkItemType] IN", wiql)

    def test_a_successful_pull_names_the_work_items_it_found(self) -> None:
        self._connect()
        items = _response({"value": [
            {"id": 11, "fields": {"System.Title": "Fix the thing",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "Task"}},
        ]})

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   side_effect=[*_wiql_results([], [11]), items]):
            verified, message = self.provider.verify_connection(["Ready"])

        self.assertTrue(verified)
        self.assertIn("11 Fix the thing", message)
        # Every query it would run, named, since each work item is polled with
        # its own and "why was this not picked up" is answered by reading them.
        self.assertIn(
            "WIQL for work item story: SELECT [System.Id] FROM WorkItems "
            "WHERE [System.WorkItemType] IN ('User Story') "
            "AND [System.State] IN ('Ready') "
            "ORDER BY [Microsoft.VSTS.Common.Priority] ASC, "
            "[System.CreatedDate] ASC",
            message)
        self.assertIn(
            "WIQL for work item task: SELECT [System.Id] FROM WorkItems "
            "WHERE [System.WorkItemType] IN ('Task') ",
            message)

    def test_an_empty_check_prints_the_custom_filter_in_the_raw_wiql(self) -> None:
        self._connect()
        settings = _settings(organization_url="https://dev.azure.com/acme",
                             client_id="client-1", client_secret="secret-1")
        settings.task_filters = {
            "azure_devops": "[Custom.Assistant] = 'Codee Agent User Account'"}
        provider = AzureDevOpsTasksProvider(settings, self.context)

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   return_value=_response({"workItems": []})):
            verified, message = provider.verify_connection(["Ready"])

        self.assertTrue(verified)
        self.assertIn("No tasks are waiting for it right now.", message)
        self.assertIn(
            "AND ([Custom.Assistant] = 'Codee Agent User Account') ORDER BY",
            message)

    def test_a_rejected_query_reports_what_azure_devops_said(self) -> None:
        self._connect()
        response = Mock(status_code=400, text="")
        response.json.return_value = {"message": "TF51005: no such field."}
        response.raise_for_status.side_effect = requests.HTTPError(
            "400 Client Error", response=response)

        with patch("codee_tasks_azure_devops.provider.requests.post",
                   return_value=response):
            verified, message = self.provider.verify_connection(["Ready"])

        self.assertFalse(verified)
        self.assertIn("HTTP 400", message)
        self.assertIn("TF51005", message)

    def test_a_missing_authorization_is_reported_not_swallowed(self) -> None:
        verified, message = self.provider.verify_connection(["Ready"])

        self.assertFalse(verified)
        self.assertIn("sign-in failed", message)


class AzureDevOpsMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))

    def _provider(self, **credentials) -> AzureDevOpsTasksProvider:
        values = {"organization_url": "https://dev.azure.com/acme",
                  "client_id": "client-1", "client_secret": "secret-1"}
        values.update(credentials)
        return AzureDevOpsTasksProvider(_settings(**values), self.context)

    def _connect(self) -> None:
        oauth_tokens.save_tokens(
            oauth.PROVIDER, access_token="at", refresh_token="rt",
            expires_at=_iso(timedelta(hours=1)), account="dev@acme.com",
            main_context=self.context)

    def test_the_server_addresses_the_organization_through_the_azure_cli(self) -> None:
        server = self._provider().mcp_server()

        self.assertEqual(server.name, "ado")
        self.assertEqual(server.command, "npx")
        self.assertEqual(server.args, ["-y", "@azure-devops/mcp@2.8.0", "acme",
                                       "--authentication", "azcli"])
        # It signs in through `az login`, so it carries no credentials of ours.
        self.assertEqual(server.env, {})

    def test_no_organization_url_yields_no_server(self) -> None:
        self.assertIsNone(self._provider(organization_url="").mcp_server())

    def test_the_check_creates_the_work_item_type_the_executor_polls(self) -> None:
        self._connect()

        steps = self._provider().mcp_check_steps("Codee check 1234")

        self.assertEqual(len(steps), 2)
        self.assertIn('"Task" work item', steps[0])
        self.assertIn("acme organization", steps[0])
        self.assertIn('title "Codee check 1234"', steps[0])
        # Nothing is said about the assignee: the poll does not filter on one.
        self.assertNotIn("assigned to", steps[0])
        self.assertIn("Done, Closed or Removed", steps[1])

    def test_no_check_steps_before_the_account_is_known(self) -> None:
        # Nothing to assign the work item to until the OAuth consent is done.
        self.assertIsNone(self._provider().mcp_check_steps("x"))


class AzureDevOpsDebugLoggingTest(unittest.TestCase):
    """What `codee-start --debug` prints when a poll comes back empty."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))
        self.provider = AzureDevOpsTasksProvider(
            _settings(organization_url="https://dev.azure.com/acme",
                      client_id="client-1", client_secret="secret-1"),
            self.context)
        oauth_tokens.save_tokens(
            oauth.PROVIDER, access_token="at", refresh_token="rt",
            expires_at=_iso(timedelta(hours=1)), account="dev@acme.com",
            main_context=self.context)

    def test_the_query_and_its_result_are_logged(self) -> None:
        items = _response({"value": [
            {"id": 11, "fields": {"System.Title": "Fix it",
                                  "System.State": "Ready",
                                  "System.WorkItemType": "User Story"}},
        ]})

        with self.assertLogs("codee_tasks_azure_devops.provider",
                             "DEBUG") as logs:
            with patch("codee_tasks_azure_devops.provider.requests.post",
                       side_effect=[*_wiql_results([11], []), items]):
                self.provider.get_tasks(["Ready"])

        output = "\n".join(logs.output)
        # One query per work item, each logged under the name it was built for.
        self.assertIn("work item story: SELECT", output)
        self.assertIn("[System.WorkItemType] IN ('User Story')", output)
        self.assertIn("[System.WorkItemType] IN ('Task')", output)
        self.assertIn("[System.State] IN ('Ready')", output)
        # Both names, so a type that was mapped is distinguishable from one
        # that passed through untouched.
        self.assertIn("11 [Ready/User Story->story]", output)

    def test_an_empty_result_still_logs_the_query_that_produced_it(self) -> None:
        with self.assertLogs("codee_tasks_azure_devops.provider",
                             "DEBUG") as logs:
            with patch("codee_tasks_azure_devops.provider.requests.post",
                       side_effect=_wiql_results([], [])):
                self.provider.get_tasks(["Ready"])

        output = "\n".join(logs.output)
        self.assertIn("WIQL for work item task: SELECT [System.Id] "
                      "FROM WorkItems", output)
        self.assertIn("WIQL for work item task matched 0 work item(s)", output)


class AzureDevOpsWorkItemTypesTest(unittest.TestCase):
    """The settings page's dropdown, gathered project by project."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))
        self.provider = AzureDevOpsTasksProvider(
            _settings(organization_url="https://dev.azure.com/acme",
                      client_id="client-1", client_secret="secret-1"),
            self.context)

    def _connect(self) -> None:
        oauth_tokens.save_tokens(
            oauth.PROVIDER, access_token="at", refresh_token="rt",
            expires_at=_iso(timedelta(hours=1)), account="dev@acme.com",
            main_context=self.context)

    def test_types_are_merged_across_the_projects(self) -> None:
        # Two projects on different process templates offer different types,
        # and both have to be pickable from one dropdown.
        self._connect()
        responses = [
            _response({"value": [{"name": "Core"}, {"name": "Web Shop"}]}),
            _response({"value": [{"name": "Task"}, {"name": "User Story"}]}),
            _response({"value": [{"name": "Task"},
                                 {"name": "Product Backlog Item"}]}),
        ]

        with patch("codee_tasks_azure_devops.provider.requests.get",
                   side_effect=responses) as get:
            types = self.provider.list_work_item_types()

        self.assertEqual(types, ["Product Backlog Item", "Task", "User Story"])
        # A project name with a space has to survive the URL it goes into.
        self.assertIn("/Web%20Shop/_apis/wit/workitemtypes",
                      get.call_args_list[2].args[0])

    def test_a_project_that_refuses_is_skipped_rather_than_fatal(self) -> None:
        # Read access to one project is enough to configure a mapping.
        self._connect()
        denied = requests.HTTPError(
            "403", response=Mock(status_code=403, text="Access denied"))
        denied.response.json.side_effect = ValueError("no body")
        refused = _response({})
        refused.raise_for_status.side_effect = denied
        responses = [
            _response({"value": [{"name": "Core"}, {"name": "Secret"}]}),
            _response({"value": [{"name": "Task"}]}),
            refused,
        ]

        with patch("codee_tasks_azure_devops.provider.requests.get",
                   side_effect=responses):
            self.assertEqual(self.provider.list_work_item_types(), ["Task"])

    def test_a_failure_that_leaves_nothing_to_show_is_raised(self) -> None:
        self._connect()
        denied = requests.HTTPError(
            "403", response=Mock(status_code=403, text="Access denied"))
        denied.response.json.side_effect = ValueError("no body")
        refused = _response({})
        refused.raise_for_status.side_effect = denied

        with patch("codee_tasks_azure_devops.provider.requests.get",
                   side_effect=[_response({"value": [{"name": "Core"}]}),
                                refused]):
            with self.assertRaises(TasksProviderError) as raised:
                self.provider.list_work_item_types()

        self.assertIn("HTTP 403", str(raised.exception))

    def test_it_refuses_before_the_oauth_consent_is_done(self) -> None:
        with patch("codee_tasks_azure_devops.provider.requests.get") as get:
            with self.assertRaises(TasksProviderError):
                self.provider.list_work_item_types()

        get.assert_not_called()


class AzureDevOpsWorkItemUrlTest(unittest.TestCase):
    """Where a human opens a work item the dashboard is showing a run for."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(self._temporary.name))

    def _provider(self, organization_url: str = "https://dev.azure.com/acme"):
        return AzureDevOpsTasksProvider(
            _settings(organization_url=organization_url), self.context)

    def test_a_work_item_id_links_to_the_organization_editor(self) -> None:
        # No project in the path: ids are unique across the organization.
        self.assertEqual(self._provider().task_url("41337"),
                         "https://dev.azure.com/acme/_workitems/edit/41337")

    def test_a_trailing_slash_does_not_double_up(self) -> None:
        self.assertEqual(self._provider("https://dev.azure.com/acme/").task_url("7"),
                         "https://dev.azure.com/acme/_workitems/edit/7")

    def test_another_provider_s_key_gets_no_link(self) -> None:
        self.assertEqual(self._provider().task_url("NIM-44025"), "")

    def test_no_organization_means_no_link(self) -> None:
        self.assertEqual(self._provider("").task_url("41337"), "")


class AzureDevOpsHistoryTest(unittest.TestCase):
    """The history of a work item, read from a small copy of the REST API."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.context = CodeeMainContext(data_dir=Path(temporary.name))
        self.provider = AzureDevOpsTasksProvider(
            _settings(organization_url="https://dev.azure.com/acme",
                      client_id="client-1", client_secret="secret-1"),
            self.context)
        oauth_tokens.save_tokens(
            oauth.PROVIDER, access_token="at", refresh_token="rt",
            expires_at=_iso(timedelta(hours=1)), account="dev@example.com",
            main_context=self.context)
        self.azure = _FakeAzureDevOps()
        request = patch("codee_tasks_azure_devops.provider.requests.request",
                        side_effect=self.azure.request)
        self.request = request.start()
        self.addCleanup(request.stop)

    def test_a_work_item_that_never_moved_has_only_its_creation(self) -> None:
        self.azure.add(7, state="New")

        keys, (task,) = self.provider.read_history("7", {})

        self.assertEqual(keys, ["7"])
        self.assertEqual((task.key, task.title, task.type, task.status),
                         ("7", "Title of 7", "User Story", "New"))
        self.assertEqual((task.parent_key, task.parent_title), ("", ""))
        self.assertEqual(task.updated, "2026-03-01T15:00:00.250000+00:00")
        self.assertEqual(task.moves, [TaskMove(
            "2026-03-01T14:00:00.600000+00:00", "New", "Anna Example", None)])

    def test_only_a_new_state_is_a_move(self) -> None:
        self.azure.add(7, state="Closed", updates=[
            _update(1, {"System.Title": {"oldValue": "a", "newValue": "b"}}),
            _state_update(2, "New", "Active", "Boris Example"),
            # A new link has no fields at all.
            {"id": 4, "rev": 3, "revisedBy": {"displayName": "Anna Example"},
             "revisedDate": "2026-03-01T14:03:00Z", "relations": {"added": []}},
            _state_update(4, "Active", "Closed", "Anna Example")])

        _, (task,) = self.provider.read_history("7", {})

        self.assertEqual(task.moves[1:], [
            TaskMove("2026-03-01T14:02:00+00:00", "Active", "Boris Example",
                     None),
            TaskMove("2026-03-01T14:04:00+00:00", "Closed", "Anna Example",
                     None)])
        self.assertEqual(task.moves[0].to_status, "New")

    def test_a_large_work_item_is_complete(self) -> None:
        self.azure.add(1000, state="S449", updates=[
            _state_update(n, f"S{n - 1}", f"S{n}") for n in range(1, 450)],
            comments=[_comment(n, f"<p>Comment <b>{n}</b></p>")
                      for n in range(1, 251)])
        for item_id in range(1, 251):
            self.azure.add(item_id, parent=1000)

        keys, histories = self.provider.read_history("1000", {})

        self.assertEqual(len(keys), 251)
        tasks = {task.key: task for task in histories}
        self.assertEqual(set(tasks), set(keys))
        story = tasks["1000"]
        self.assertEqual([move.to_status for move in story.moves],
                         [f"S{n}" for n in range(450)])
        self.assertEqual([comment.summary for comment in story.comments],
                         [f"Comment {n}" for n in range(1, 251)])
        self.assertEqual(tasks["250"].parent_key, "1000")
        self.assertEqual(tasks["250"].parent_title, "Title of 1000")

    def test_a_comment_has_its_author_and_markdown(self) -> None:
        # The project is part of the address, and its name can have a space.
        self.azure.add(7, project="Web Shop", comments=[
            _comment(5, "<div>Too <b>small</b></div>")])

        _, (task,) = self.provider.read_history("7", {})

        self.assertEqual(task.comments, [TaskComment(
            "5", "2026-03-01T14:05:00+00:00", "Anna Example", None,
            "Too small", "Too **small**")])
        self.assertIn("Web%20Shop/_apis/wit/workItems/7/comments",
                      self.azure.calls)

    def test_the_title_of_a_parent_outside_the_family_is_read(self) -> None:
        self.azure.add(1)
        self.azure.add(2, parent=1)
        # The account has no access to the parent of this one.
        self.azure.add(3, parent=99)

        _, (task,) = self.provider.read_history("2", {})
        _, (hidden,) = self.provider.read_history("3", {})

        self.assertEqual((task.parent_key, task.parent_title),
                         ("1", "Title of 1"))
        self.assertEqual((hidden.parent_key, hidden.parent_title), ("99", ""))

    def test_only_a_changed_work_item_is_read_in_full(self) -> None:
        self.azure.add(1)
        self.azure.add(2, parent=1)
        _, histories = self.provider.read_history("1", {})
        saved = {task.key: task.updated for task in histories}
        self.azure.calls.clear()

        self.assertEqual(self.provider.read_history("1", saved),
                         (["1", "2"], []))
        self.assertEqual(self.azure.calls,
                         ["_apis/wit/wiql", "_apis/wit/workitemsbatch"])

        saved["2"] = "2026-01-01T00:00:00+00:00"
        _, (changed,) = self.provider.read_history("1", saved)

        self.assertEqual((changed.key, changed.parent_title),
                         ("2", "Title of 1"))

    def test_an_unknown_work_item_is_empty(self) -> None:
        self.azure.add(8, parent=9)

        self.assertEqual(self.provider.read_history("7", {}), ([], []))
        self.assertEqual(self.provider.read_history("9", {}), ([], []))

    def test_a_key_of_another_provider_is_empty_without_a_request(self) -> None:
        for key in ("DEMO-1", "", "-7", "7.5", "\u00b2"):
            with self.subTest(key):
                self.assertEqual(self.provider.read_history(key, {}), ([], []))
        self.request.assert_not_called()

    def test_changed_tasks_asks_for_a_little_more_time(self) -> None:
        self.azure.add(1)
        self.azure.add(2, parent=1)

        changed = self.provider.changed_tasks("2026-03-01T16:30:00.5+02:00")

        self.assertEqual(changed, [
            ChangedTask("1", "", "2026-03-01T15:00:00.250000+00:00"),
            ChangedTask("2", "1", "2026-03-01T15:00:00.250000+00:00")])
        self.assertIn("[System.ChangedDate] >= '2026-03-01T14:28:00Z'",
                      self.azure.last_query)

    def test_changed_tasks_reads_every_page(self) -> None:
        for item_id in range(1, 451):
            self.azure.add(item_id)

        with patch("codee_tasks_azure_devops.provider._QUERY_PAGE", 225):
            changed = self.provider.changed_tasks("2026-03-01T12:00:00+00:00")

        self.assertEqual([task.key for task in changed],
                         [str(item_id) for item_id in range(1, 451)])

    def test_a_sign_in_that_expired_is_not_an_unknown_work_item(self) -> None:
        oauth_tokens.delete_tokens(oauth.PROVIDER, main_context=self.context)

        with self.assertRaisesRegex(TasksProviderError, "sign-in failed"):
            self.provider.read_history("7", {})
        with self.assertRaisesRegex(TasksProviderError, "sign-in failed"):
            self.provider.changed_tasks("2026-03-01T12:00:00+00:00")
        self.request.assert_not_called()

    def test_a_failure_says_what_azure_devops_said(self) -> None:
        refused = _response({"message": "TF400733: The request was canceled."},
                            status_code=429)
        refused.raise_for_status.side_effect = requests.HTTPError(
            "429", response=refused)
        # A token that is not valid can give a sign-in page with status 203.
        page = _response({}, status_code=203)
        page.json.side_effect = requests.JSONDecodeError("no JSON", "<html>", 0)
        for answer, text in (
                ([refused], "HTTP 429: TF400733"),
                ([page], "not JSON"),
                (requests.Timeout("no answer after 30 s"), "no answer")):
            with self.subTest(text):
                self.request.side_effect = answer
                with self.assertRaisesRegex(TasksProviderError, text):
                    self.provider.read_history("7", {})
                self.assertEqual(self.request.call_args.kwargs["timeout"], 30)


def _time(minute: int) -> str:
    at = datetime(2026, 3, 1, 14, tzinfo=timezone.utc) + timedelta(minutes=minute)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _update(minute: int, fields: dict, author: str = "Anna Example") -> dict:
    return {"id": minute + 1, "rev": minute + 1,
            "revisedBy": {"displayName": author},
            # The time of the next update. The last update has this one.
            "revisedDate": "9999-01-01T00:00:00Z",
            "fields": {**fields, "System.ChangedDate": {
                "oldValue": _time(minute - 1), "newValue": _time(minute)}}}


def _state_update(minute: int, old: str, new: str,
                  author: str = "Anna Example") -> dict:
    return _update(minute, {
        "System.State": {"oldValue": old, "newValue": new}}, author)


def _comment(minute: int, html: str) -> dict:
    return {"id": minute, "version": 1, "text": "as it was written",
            "renderedText": html, "createdDate": _time(minute),
            "createdBy": {"displayName": "Anna Example"}}


class _FakeAzureDevOps:
    """Answers as the Microsoft documentation of the REST API 7.1 says."""

    def __init__(self) -> None:
        self.items: dict[int, dict] = {}
        self.updates: dict[int, list[dict]] = {}
        self.comments: dict[int, list[dict]] = {}
        self.calls: list[str] = []
        self.last_query = ""

    def add(self, item_id: int, state: str = "New", parent: int | None = None,
            project: str = "Shop", updates: list[dict] | None = None,
            comments: list[dict] | None = None) -> None:
        self.items[item_id] = {
            "System.Title": f"Title of {item_id}",
            "System.State": state,
            "System.WorkItemType": "Task" if parent else "User Story",
            "System.TeamProject": project,
            "System.CreatedDate": "2026-03-01T14:00:00.6Z",
            "System.CreatedBy": {"displayName": "Anna Example"},
            "System.ChangedDate": "2026-03-01T15:00:00.25Z"}
        # A work item without a parent does not have this field.
        if parent:
            self.items[item_id]["System.Parent"] = parent
        first_state = next(
            (update["fields"]["System.State"]["oldValue"]
             for update in updates or []
             if "System.State" in update.get("fields", {})), state)
        created = _update(0, {"System.State": {"newValue": first_state},
                              "System.AssignedTo": {}})
        self.updates[item_id] = [created, *(updates or [])]
        self.comments[item_id] = comments or []

    def request(self, method: str, url: str, params: dict, json: dict | None,
                **_options) -> Mock:
        path = url.removeprefix("https://dev.azure.com/acme/")
        self.calls.append(path)
        if path.endswith("/comments"):
            assert params["api-version"] == "7.1-preview.4"
            assert params["$expand"] == "renderedText"
        else:
            assert params["api-version"] == "7.1"
        if (method, path) == ("POST", "_apis/wit/wiql"):
            return _response(self._query(params, json["query"]))
        if (method, path) == ("POST", "_apis/wit/workitemsbatch"):
            return _response(self._batch(json))
        assert method == "GET"
        item_id = int(path.split("/")[-2])
        if path == f"_apis/wit/workItems/{item_id}/updates":
            # Smaller pages than asked for: no largest page is documented.
            start = params["$skip"]
            page = self.updates[item_id][start:start + min(params["$top"], 150)]
            return _response({"count": len(page), "value": page})
        return _response(self._comment_page(item_id, params))

    def _query(self, params: dict, query: str) -> dict:
        self.last_query = query
        last_id = int(re.search(r"\[System.Id\] > (\d+)", query)[1])
        found = [item_id for item_id in sorted(self.items) if item_id > last_id]
        family = re.search(
            r"\(\[System.Id\] = (\d+) OR \[System.Parent\] = \1\)", query)
        if family:
            found = [item_id for item_id in found if int(family[1]) in (
                item_id, self.items[item_id].get("System.Parent"))]
        else:
            # Without this, WIQL refuses a time after the date.
            assert params["timePrecision"] == "true"
        return {"queryType": "flat", "workItems": [
            {"id": item_id} for item_id in found[:params["$top"]]]}

    def _batch(self, payload: dict) -> dict:
        assert 0 < len(payload["ids"]) <= 200
        assert payload["errorPolicy"] == "Omit"
        value = [{"id": item_id, "fields": {
            name: self.items[item_id][name] for name in payload["fields"]
            if name in self.items[item_id]}} if item_id in self.items else None
            for item_id in payload["ids"]]
        return {"count": len(value), "value": value}

    def _comment_page(self, item_id: int, params: dict) -> dict:
        # The newest comment comes first.
        comments = self.comments[item_id][::-1]
        start = int(params.get("continuationToken", 0))
        end = start + min(params["$top"], 100)
        page = {"totalCount": len(comments), "comments": comments[start:end]}
        if end < len(comments):
            page["continuationToken"] = str(end)
        return page


def main():
    print("OK")


if __name__ == "__main__":
    unittest.main()
