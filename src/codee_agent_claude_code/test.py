import base64
import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, urlparse

import requests

from codee_agent_claude_code import credentials, oauth, provider
from codee_agent_claude_code.account import (
    AccountUnavailable, fetch_account, read_account)
from codee_agent_claude_code.provider import ClaudeCodeAgent
from codee_agent_claude_code.usage import (
    OAUTH_BETA, UsageRateLimited, UsageUnavailable, fetch_usage, read_usage)
from codee_main_context.context import Settings

SESSION = "82232f47-df60-4cb3-8c3a-de12074c9205"


def _completed(result: str = "ok", returncode: int = 0, stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["claude"], returncode=returncode, stderr=stderr,
        stdout=json.dumps({"result": result}))


def _response(status_code: int, text: str = "", json_body=None):
    """One usage endpoint reply, as requests hands it back."""
    response = Mock(spec=["status_code", "text", "json"])
    response.status_code = status_code
    response.text = text
    response.json = Mock(
        return_value=json_body if json_body is not None else {})
    return response


class ClaudeCodeRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = ClaudeCodeAgent(Settings(), Path("/repo"))

    def _run(self, model: str = "", effort: str = "") -> list[str]:
        with patch("subprocess.run", return_value=_completed()) as run:
            self.agent.run("/do-it CORE-1", SESSION, model, effort=effort)
        return run.call_args.args[0]

    def test_the_skill_effort_is_passed_on_the_command_line(self) -> None:
        cmd = self._run("claude-opus-5-5", "xhigh")

        self.assertEqual(cmd[cmd.index("--effort") + 1], "xhigh")

    def test_no_effort_leaves_the_model_on_its_default(self) -> None:
        self.assertNotIn("--effort", self._run("claude-opus-5-5"))

    def test_continuing_keeps_the_effort(self) -> None:
        with patch("subprocess.run", return_value=_completed()) as run:
            self.agent.continue_conversation("And now?", SESSION, effort="low")

        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")

    def test_a_note_is_not_in_the_message(self) -> None:
        for run_agent in (self.agent.run, self.agent.continue_conversation):
            with patch("subprocess.run", return_value=_completed()) as run:
                run_agent("/do-it", SESSION, system_note="From Ann")
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("-p") + 1], "/do-it")
            self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1],
                             "From Ann")
        self.assertNotIn("--append-system-prompt", self._run())

    def test_a_skill_run_leaves_the_model_to_the_frontmatter(self) -> None:
        # Claude Code reads the skill's `model:` itself; a flag would override it.
        self.assertNotIn("--model", self._run())

    def test_an_explicit_model_is_passed_on_the_command_line(self) -> None:
        cmd = self._run(model="opus")

        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")

    def test_continuing_uses_resume_instead_of_starting_a_session(self) -> None:
        with patch("subprocess.run", return_value=_completed()) as run:
            self.agent.continue_conversation("And now?", SESSION)

        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--resume") + 1], SESSION)
        self.assertNotIn("--session-id", cmd)

    def test_cli_output_is_decoded_as_utf8(self) -> None:
        with patch("subprocess.run", return_value=_completed()) as run:
            self.agent.run("/do-it CORE-1", SESSION)

        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(run.call_args.kwargs["errors"], "replace")

    def test_missing_captured_streams_do_not_raise_type_error(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["claude"], returncode=0, stdout=None, stderr=None)

        with patch("subprocess.run", return_value=completed):
            self.assertEqual(self.agent.run("/do-it CORE-1", SESSION), "")


AUTH_ERROR = "Failed to authenticate: OAuth session expired and could not be refreshed"


def _auth_failed():
    """A run the CLI could not authenticate, as it actually reports one."""
    return subprocess.CompletedProcess(
        args=["claude"], returncode=1,
        stderr="Warning: no stdin data received in 3s, proceeding without it.",
        stdout=json.dumps({"is_error": True, "subtype": "success",
                           "result": AUTH_ERROR}))


class ClaudeCodeAuthFailureTest(unittest.TestCase):
    """A run that cannot authenticate, and the one retry after a recovery."""

    def setUp(self) -> None:
        self.agent = ClaudeCodeAgent(Settings(), Path("/repo"))
        self.addCleanup(provider.set_auth_recovery, None)

    def test_the_reason_is_read_from_the_result_not_from_stderr(self) -> None:
        # stderr held only an unrelated warning, which is all the log said.
        with patch("subprocess.run", return_value=_auth_failed()):
            with self.assertRaises(provider.ClaudeAuthFailed) as raised:
                self.agent.run("/do-it CORE-1", SESSION)

        self.assertIn("OAuth session expired", str(raised.exception))

    def test_other_failures_also_report_the_result(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["claude"], returncode=1, stderr="Warning: noise",
            stdout=json.dumps({"is_error": True, "result": "Over budget"}))

        with patch("subprocess.run", return_value=completed):
            with self.assertRaises(RuntimeError) as raised:
                self.agent.run("/do-it CORE-1", SESSION)

        self.assertNotIsInstance(raised.exception, provider.ClaudeAuthFailed)
        self.assertIn("Over budget", str(raised.exception))

    def test_a_successful_answer_about_oauth_is_not_an_auth_failure(self) -> None:
        answer = _completed("Fixed the bug where an OAuth token has expired")

        with patch("subprocess.run", return_value=answer):
            self.assertIn("OAuth", self.agent.run("/do-it CORE-1", SESSION))

    def test_a_recovered_run_is_tried_again_on_the_same_session(self) -> None:
        recovery = Mock(return_value=True)
        provider.set_auth_recovery(recovery)

        with patch("subprocess.run",
                   side_effect=[_auth_failed(), _completed("done")]) as run, \
                patch("codee_agent_claude_code.provider._transcript",
                      return_value=Path("/x.jsonl")):
            self.assertEqual(self.agent.run("/do-it CORE-1", SESSION), "done")

        recovery.assert_called_once()
        retry = run.call_args_list[1].args[0]
        # The failed attempt already wrote the session, so it is resumed.
        self.assertEqual(retry[retry.index("--resume") + 1], SESSION)

    def test_a_session_never_written_is_started_again_on_retry(self) -> None:
        provider.set_auth_recovery(Mock(return_value=True))

        with patch("subprocess.run",
                   side_effect=[_auth_failed(), _completed("done")]) as run, \
                patch("codee_agent_claude_code.provider._transcript",
                      return_value=None):
            self.agent.run("/do-it CORE-1", SESSION)

        self.assertIn("--session-id", run.call_args_list[1].args[0])

    def test_it_is_retried_once_only(self) -> None:
        provider.set_auth_recovery(Mock(return_value=True))

        with patch("subprocess.run", return_value=_auth_failed()) as run:
            with self.assertRaises(provider.ClaudeAuthFailed):
                self.agent.run("/do-it CORE-1", SESSION)

        self.assertEqual(run.call_count, 2)

    def test_no_usable_account_means_no_retry(self) -> None:
        provider.set_auth_recovery(Mock(return_value=False))

        with patch("subprocess.run", return_value=_auth_failed()) as run:
            with self.assertRaises(provider.ClaudeAuthFailed):
                self.agent.run("/do-it CORE-1", SESSION)

        self.assertEqual(run.call_count, 1)

    def test_a_failing_recovery_reports_the_runs_own_error(self) -> None:
        provider.set_auth_recovery(Mock(side_effect=OSError("disk full")))

        with patch("subprocess.run", return_value=_auth_failed()):
            with self.assertRaises(provider.ClaudeAuthFailed):
                self.agent.run("/do-it CORE-1", SESSION)

    def test_the_best_model_is_a_version_free_alias(self) -> None:
        # The alias tracks the newest Opus, so no release needs an edit here.
        self.assertEqual(ClaudeCodeAgent.best_model(), "opus")
        self.assertGreaterEqual(len(ClaudeCodeAgent.best_models()), 3)

    def test_only_an_unavailable_model_is_reported_as_one(self) -> None:
        for message, expected in (
            ("Claude CLI exited 1: There's an issue with the selected model "
             "(claude-nope-9). It may not exist or you may not have access to "
             "it. Run --model to pick a different model.", True),
            ("Claude CLI exited 1: You've hit your session limit", False),
        ):
            with self.subTest(message):
                self.assertIs(ClaudeCodeAgent.is_model_unavailable(
                    RuntimeError(message)), expected)

    def test_opus_5_5_is_available_in_the_model_catalog(self) -> None:
        models = [(model.id, model.name) for model in self.agent.list_models()]

        self.assertIn(("claude-opus-5-6", "Claude Opus 5.6"), models)
        self.assertIn(("claude-sonnet-5-6", "Claude Sonnet 5.6"), models)
        self.assertIn(("claude-opus-5-5", "Claude Opus 5.5"), models)

    def test_fable_5_2_is_available_in_the_model_catalog(self) -> None:
        models = {model.id: model for model in self.agent.list_models()}

        self.assertEqual(models["claude-fable-5-2"].name, "Claude Fable 5.2")
        self.assertEqual(models["claude-fable-5-2"].efforts,
                         ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(models["claude-fable-5-2"].default_effort, "high")

    def test_the_catalog_carries_each_models_effort_levels(self) -> None:
        models = {model.id: model for model in self.agent.list_models()}

        self.assertEqual(models["claude-opus-5-5"].efforts,
                         ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(models["claude-opus-5-5"].default_effort, "medium")
        self.assertEqual(models["claude-opus-5-6"].default_effort, "medium")
        self.assertEqual(models["claude-sonnet-5-6"].default_effort, "medium")
        # The 4.6 generation predates xhigh, and Haiku has no effort at all.
        self.assertNotIn("xhigh", models["claude-opus-4-6"].efforts)
        self.assertEqual(models["claude-haiku-4-5"].efforts, ())
        self.assertEqual(models["haiku"].efforts, ())


class ClaudeCodeUsageTest(unittest.TestCase):
    """Reading a subscription's remaining allowance out of the usage response."""

    def test_a_fresh_account_is_not_limited(self) -> None:
        usage = read_usage({
            "five_hour": {"utilization": 1.0, "locked_reason": None},
            "seven_day": {"utilization": 70.0, "locked_reason": None},
        })

        self.assertFalse(usage.limited)
        self.assertEqual(usage.windows, {"five_hour": 1.0, "seven_day": 70.0})

    def test_a_full_session_window_is_limited(self) -> None:
        usage = read_usage({"five_hour": {"utilization": 100.0},
                            "seven_day": {"utilization": 12.0}})

        self.assertTrue(usage.limited)
        self.assertIn("five_hour", usage.reason)

    def test_a_full_weekly_window_is_limited(self) -> None:
        usage = read_usage({"five_hour": {"utilization": 0.0},
                            "seven_day": {"utilization": 100.0}})

        self.assertTrue(usage.limited)
        self.assertIn("seven_day", usage.reason)

    def test_a_locked_window_is_limited_whatever_it_has_spent(self) -> None:
        # Suspended or over a spend cap: the key stops working just as firmly
        # as a full window, and the percentage alone would never say so.
        usage = read_usage({"five_hour": {"utilization": 3.0,
                                          "locked_reason": "spend_cap"}})

        self.assertTrue(usage.limited)
        self.assertIn("spend_cap", usage.reason)

    def test_a_per_model_window_is_not_rotated_on(self) -> None:
        # A scoped weekly stops one model, not the key. Rotating on it would
        # burn through every subscription for a limit the agent never hit.
        usage = read_usage({"five_hour": {"utilization": 4.0},
                            "seven_day": {"utilization": 9.0},
                            "seven_day_opus": {"utilization": 100.0}})

        self.assertFalse(usage.limited)

    def test_a_window_the_endpoint_stops_reporting_reads_as_fine(self) -> None:
        # The response has grown fields over time. A missing one must not pin
        # the executor to a key by looking like an error.
        self.assertFalse(read_usage({}).limited)
        self.assertFalse(read_usage({"five_hour": None}).limited)
        self.assertFalse(read_usage(
            {"five_hour": {"utilization": None}}).limited)

    def test_a_rejected_key_counts_as_spent(self) -> None:
        # Expired or revoked. As unusable as an exhausted one, and the same
        # answer is the right one: rotate off it.
        with patch("requests.get", return_value=_response(401)):
            usage = fetch_usage("dead-key")

        self.assertTrue(usage.limited)
        self.assertIn("401", usage.reason)

    def test_being_asked_too_often_is_its_own_kind_of_unanswered(self) -> None:
        # Callers that only want a number keep catching UsageUnavailable; the
        # poller that caused it needs to tell this one apart so it can wait.
        with patch("requests.get", return_value=_response(429, "slow down")):
            with self.assertRaises(UsageRateLimited):
                fetch_usage("key")

    def test_a_server_error_leaves_the_question_unanswered(self) -> None:
        with patch("requests.get", return_value=_response(503, "upstream down")):
            with self.assertRaises(UsageUnavailable):
                fetch_usage("key")

    def test_an_unreachable_endpoint_leaves_the_question_unanswered(self) -> None:
        with patch("requests.get",
                   side_effect=requests.ConnectionError("no route")):
            with self.assertRaises(UsageUnavailable):
                fetch_usage("key")

    def test_the_key_is_sent_as_a_bearer_token(self) -> None:
        with patch("requests.get", return_value=_response(
                200, json_body={"five_hour": {"utilization": 0.0}})) as get:
            fetch_usage("key-one")

        headers = get.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer key-one")
        self.assertEqual(headers["anthropic-beta"], OAUTH_BETA)


class ClaudeCodeCredentialsTest(unittest.TestCase):
    """The one field Codee writes in Claude Code's credentials file."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.home = Path(self._temporary.name)
        environment = patch.dict(
            os.environ, {credentials.CONFIG_DIR_ENV: str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.path = self.home / credentials.CREDENTIALS_NAME

    def test_the_config_dir_override_is_followed(self) -> None:
        # An installation that moved its config must not get a second
        # credentials file written next to a directory nothing reads.
        self.assertEqual(credentials.credentials_file(), self.path)

    def test_a_missing_file_reads_as_no_token(self) -> None:
        self.assertEqual(credentials.read_access_token(), "")

    def test_an_unreadable_file_reads_as_no_token(self) -> None:
        self.path.write_text("{not json")

        self.assertEqual(credentials.read_access_token(), "")

    def test_signing_in_creates_the_file_when_there_is_none(self) -> None:
        credentials.write_credentials("token-1", "refresh-1", 1789300823639)

        self.assertEqual(credentials.read_access_token(), "token-1")

    def test_the_refresh_token_and_expiry_are_written_too(self) -> None:
        # A session token is good for hours and an agent run can take two, so
        # the CLI has to be left able to renew it mid-run. Writing the access
        # token alone would strand a long run the moment it aged out.
        credentials.write_credentials("token-1", "refresh-1", 1789300823639,
                                      scopes="user:profile user:inference",
                                      subscription_type="max")

        stored = json.loads(self.path.read_text())["claudeAiOauth"]
        self.assertEqual(stored["refreshToken"], "refresh-1")
        self.assertEqual(stored["expiresAt"], 1789300823639)
        self.assertEqual(stored["scopes"], ["user:profile", "user:inference"])
        self.assertEqual(stored["subscriptionType"], "max")

    def test_signing_in_reads_back_as_the_whole_credential(self) -> None:
        credentials.write_credentials("token-1", "refresh-1", 1789300823639)

        stored = credentials.read_credentials()

        self.assertEqual(stored.access_token, "token-1")
        self.assertEqual(stored.refresh_token, "refresh-1")
        self.assertEqual(stored.expires_at, 1789300823639)

    def test_what_the_file_already_says_about_the_plan_is_not_blanked(self) -> None:
        # A caller that knows neither must not wipe what a previous sign-in
        # recorded; only a sign-in reports the scopes and the plan.
        credentials.write_credentials("token-1", "refresh-1", 1,
                                      scopes="user:profile",
                                      subscription_type="max")

        credentials.write_credentials("token-2", "refresh-2", 2)

        stored = json.loads(self.path.read_text())["claudeAiOauth"]
        self.assertEqual(stored["accessToken"], "token-2")
        self.assertEqual(stored["scopes"], ["user:profile"])
        self.assertEqual(stored["subscriptionType"], "max")

    def test_anything_else_in_the_file_survives(self) -> None:
        self.path.write_text(json.dumps({"somethingElse": {"kept": True}}))

        credentials.write_credentials("token-1")

        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["somethingElse"], {"kept": True})

    def test_writing_leaves_no_temp_file_behind(self) -> None:
        credentials.write_credentials("token-1")

        self.assertEqual([path.name for path in self.home.iterdir()],
                         [credentials.CREDENTIALS_NAME])

    PROFILE = {
        "account": {"uuid": "acc-2", "email": "two@example.com",
                    "display_name": "Two"},
        "organization": {"uuid": "org-2", "name": "Two Ltd",
                         "has_extra_usage_enabled": False},
    }

    def test_the_signed_in_account_is_named_in_the_global_config(self) -> None:
        config = self.home / credentials.GLOBAL_CONFIG_NAME
        config.write_text(json.dumps({
            "numStartups": 4,
            "oauthAccount": {"emailAddress": "one@example.com",
                             "organizationRole": "admin"}}))

        self.assertTrue(credentials.write_oauth_account(self.PROFILE))

        stored = json.loads(config.read_text())
        self.assertEqual(stored["numStartups"], 4)
        # Replaced, not merged: the old account's role must not describe
        # the new one.
        self.assertEqual(stored["oauthAccount"], {
            "accountUuid": "acc-2", "emailAddress": "two@example.com",
            "displayName": "Two", "organizationUuid": "org-2",
            "organizationName": "Two Ltd", "hasExtraUsageEnabled": False})

    def test_a_cli_that_never_ran_gets_no_global_config(self) -> None:
        self.assertFalse(credentials.write_oauth_account(self.PROFILE))

        self.assertFalse(
            (self.home / credentials.GLOBAL_CONFIG_NAME).exists())


class ClaudeCodeKeychainTest(unittest.TestCase):
    """On macOS the CLI reads its credentials from the Keychain first."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        home = Path(self._temporary.name)
        self._uses_keychain = credentials._uses_keychain
        # The file goes to a temp home; the Keychain is never really touched.
        for patcher in (patch.object(Path, "home", return_value=home),
                        patch.object(credentials, "_uses_keychain",
                                     return_value=True),
                        patch.dict(os.environ, {"USER": "someone"})):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop(credentials.CONFIG_DIR_ENV, None)
        self.path = home / ".claude" / credentials.CREDENTIALS_NAME

    @staticmethod
    def _found(payload: dict) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

    def test_the_keychain_wins_over_the_file(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "from-file"}}))
        with patch("subprocess.run", return_value=self._found(
                {"claudeAiOauth": {"accessToken": "from-keychain"}})):
            self.assertEqual(credentials.read_access_token(), "from-keychain")

    def test_signing_in_writes_the_keychain_and_the_file(self) -> None:
        existing = {"claudeAiOauth": {"accessToken": "old",
                                      "subscriptionType": "max"},
                    "mcpOAuth": {"kept": True}}
        with patch("subprocess.run", side_effect=[
                self._found(existing),
                subprocess.CompletedProcess([], 0, "", "")]) as run:
            credentials.write_credentials("token-2", "refresh-2", 2)

        command = run.call_args_list[1]
        self.assertEqual(command.args[0], ["security", "-i"])
        # The secret goes in on stdin, never on the command line.
        script = command.kwargs["input"]
        self.assertIn('-a "someone" -s "Claude Code-credentials"', script)
        written = json.loads(bytes.fromhex(
            script.split('-X "')[1].split('"')[0]))
        self.assertEqual(written["claudeAiOauth"]["accessToken"], "token-2")
        self.assertEqual(written["claudeAiOauth"]["subscriptionType"], "max")
        self.assertEqual(written["mcpOAuth"], {"kept": True})
        self.assertEqual(json.loads(self.path.read_text())
                         ["claudeAiOauth"]["accessToken"], "token-2")

    def test_a_keychain_that_refuses_the_write_is_an_error(self) -> None:
        with patch("subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 44, "", "not found"),
                subprocess.CompletedProcess([], 1, "", "denied")]), \
                self.assertRaises(credentials.CredentialsUnwritable):
            credentials.write_credentials("token-2", "refresh-2", 2)

    def test_a_moved_config_dir_leaves_the_default_item_alone(self) -> None:
        # The CLI files a moved config's credentials under another item name,
        # so the default item would be the wrong one to write.
        uses_keychain = self._uses_keychain
        with patch.object(credentials.sys, "platform", "darwin"), \
                patch.object(credentials.shutil, "which",
                             return_value="/usr/bin/security"):
            self.assertTrue(uses_keychain())
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: "/elsewhere"}):
                self.assertFalse(uses_keychain())


class ClaudeCodeAccountTest(unittest.TestCase):
    """Reading which account an access key belongs to."""

    PROFILE = {
        "account": {"email": "someone@example.com", "display_name": "Someone",
                    "full_name": "Some One"},
        "organization": {"name": "Example Ltd"},
    }

    def test_the_email_is_what_identifies_the_subscription(self) -> None:
        # Two subscriptions of the same person share a name but never an email.
        self.assertEqual(read_account(self.PROFILE), "someone@example.com")

    def test_a_profile_with_no_email_falls_back_to_a_name(self) -> None:
        # Vague beats blank: a row with no label reads as a failed lookup.
        profile = {"account": {"display_name": "Someone"},
                   "organization": {"name": "Example Ltd"}}

        self.assertEqual(read_account(profile), "Someone")

    def test_a_profile_with_no_account_falls_back_to_the_organization(self) -> None:
        self.assertEqual(read_account({"organization": {"name": "Example Ltd"}}),
                         "Example Ltd")

    def test_a_profile_naming_nobody_names_nobody(self) -> None:
        self.assertEqual(read_account({}), "")
        self.assertEqual(read_account({"account": None}), "")
        self.assertEqual(read_account({"account": {"email": "  "}}), "")

    def test_the_account_is_fetched_as_the_key_s_owner(self) -> None:
        with patch("requests.get", return_value=_response(
                200, json_body=self.PROFILE)) as get:
            self.assertEqual(fetch_account("key-one"), "someone@example.com")

        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"],
                         "Bearer key-one")

    def test_a_rejected_key_has_no_account_to_show(self) -> None:
        with patch("requests.get", return_value=_response(401)):
            with self.assertRaises(AccountUnavailable):
                fetch_account("dead-key")

    def test_a_refusal_says_what_the_api_said(self) -> None:
        # A key revoked and a key short of a scope are both 401, and only the
        # body tells them apart — so it has to reach the page, not just a
        # generic "rejected" nobody can act on.
        with patch("requests.get", return_value=_response(
                401, '{"error":{"message":"missing scope user:profile"}}')):
            with self.assertRaises(AccountUnavailable) as refused:
                fetch_account("key-one")

        self.assertIn("401", str(refused.exception))
        self.assertIn("missing scope user:profile", str(refused.exception))

    def test_an_unreachable_endpoint_has_no_account_to_show(self) -> None:
        with patch("requests.get",
                   side_effect=requests.ConnectionError("no route")):
            with self.assertRaises(AccountUnavailable):
                fetch_account("key-one")

    def test_a_profile_naming_nobody_is_not_an_answer(self) -> None:
        # Caching "" would label the row blank for good and never ask again.
        with patch("requests.get", return_value=_response(200, json_body={})):
            with self.assertRaises(AccountUnavailable):
                fetch_account("key-one")


class ClaudeCodeSignInTest(unittest.TestCase):
    """The OAuth flow Codee connects an account with, the same one `claude /login` runs."""

    TOKEN_RESPONSE = {"access_token": "access-1", "refresh_token": "refresh-1",
                      "expires_in": 3600, "scope": "user:profile user:inference",
                      "subscription_type": "max"}

    def test_the_authorization_url_names_the_claude_code_client(self) -> None:
        # The whole reason for this flow: the client it signs in through is
        # what decides the scopes, and those are what let the token be asked
        # whose account it is and how much allowance it has left.
        url = oauth.start_authorization().url

        self.assertTrue(url.startswith(oauth.AUTHORIZE_URL))
        self.assertIn(f"client_id={oauth.CLIENT_ID}", url)
        self.assertIn("user%3Aprofile", url)
        self.assertIn("user%3Ainference", url)

    def test_the_authorization_url_redirects_to_the_page_that_prints_the_code(self) -> None:
        # Codee has no callback Anthropic would accept, and the machine may
        # have no browser at all, so this is the only flow that can work here.
        self.assertIn(quote(oauth.MANUAL_REDIRECT_URI, safe=""),
                      oauth.start_authorization().url)

    def test_the_challenge_is_the_sha256_of_the_verifier(self) -> None:
        # PKCE, and the reason the verifier must never leave the server: it is
        # what proves the code was redeemed by whoever asked for it.
        authorization = oauth.start_authorization()

        expected = base64.urlsafe_b64encode(
            hashlib.sha256(authorization.code_verifier.encode()).digest()
        ).decode().rstrip("=")
        query = parse_qs(urlparse(authorization.url).query)
        self.assertEqual(query["code_challenge"], [expected])
        self.assertEqual(query["code_challenge_method"], ["S256"])

    def test_two_sign_ins_share_no_secrets(self) -> None:
        first, second = oauth.start_authorization(), oauth.start_authorization()

        self.assertNotEqual(first.state, second.state)
        self.assertNotEqual(first.code_verifier, second.code_verifier)

    def test_the_pasted_code_is_split_from_the_state(self) -> None:
        # Anthropic prints them joined, and the whole string is what gets
        # copied.
        self.assertEqual(oauth.split_code("the-code#the-state"),
                         ("the-code", "the-state"))

    def test_a_bare_code_is_accepted_with_no_state(self) -> None:
        self.assertEqual(oauth.split_code("  the-code  "), ("the-code", ""))

    def test_exchanging_a_code_yields_the_account_s_tokens(self) -> None:
        with patch("requests.post", return_value=_response(
                200, json_body=self.TOKEN_RESPONSE)) as post:
            tokens = oauth.exchange_code("the-code", "the-state", "verifier")

        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["grant_type"], "authorization_code")
        self.assertEqual(sent["code"], "the-code")
        self.assertEqual(sent["code_verifier"], "verifier")
        self.assertEqual(sent["redirect_uri"], oauth.MANUAL_REDIRECT_URI)
        self.assertEqual(tokens.access_token, "access-1")
        self.assertEqual(tokens.refresh_token, "refresh-1")
        self.assertEqual(tokens.subscription_type, "max")
        self.assertIn("user:profile", tokens.scopes)

    def test_the_expiry_comes_back_in_milliseconds(self) -> None:
        # The unit the CLI's credentials file uses; seconds would land in 1970
        # and expire the account the moment it was connected.
        before = time.time()

        with patch("requests.post", return_value=_response(
                200, json_body=self.TOKEN_RESPONSE)):
            tokens = oauth.exchange_code("the-code", "the-state", "verifier")

        self.assertAlmostEqual(tokens.expires_at, (before + 3600) * 1000,
                               delta=5000)

    def test_a_response_naming_no_lifetime_reads_as_already_expired(self) -> None:
        # So the next use renews it rather than trusting a token of unknown age.
        with patch("requests.post", return_value=_response(
                200, json_body={"access_token": "access-1"})):
            self.assertEqual(
                oauth.exchange_code("c", "s", "v").expires_at, 0)

    def test_a_spent_code_says_what_went_wrong(self) -> None:
        # By far the most likely failure — the code is single-use and expires
        # in minutes — and "401" alone would send the user looking at their
        # account instead of at the clock.
        with patch("requests.post", return_value=_response(401)):
            with self.assertRaises(oauth.OAuthApiError) as refused:
                oauth.exchange_code("the-code", "the-state", "verifier")

        self.assertIn("once", str(refused.exception))

    def test_a_response_carrying_no_token_is_a_failure(self) -> None:
        with patch("requests.post", return_value=_response(200, json_body={})):
            with self.assertRaises(oauth.OAuthApiError):
                oauth.exchange_code("the-code", "the-state", "verifier")

    def test_renewing_sends_the_refresh_token_and_the_same_scopes(self) -> None:
        with patch("requests.post", return_value=_response(
                200, json_body=self.TOKEN_RESPONSE)) as post:
            tokens = oauth.refresh_tokens("refresh-0")

        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["grant_type"], "refresh_token")
        self.assertEqual(sent["refresh_token"], "refresh-0")
        self.assertEqual(sent["scope"], " ".join(oauth.SCOPES))
        self.assertEqual(tokens.access_token, "access-1")

    def test_an_unreachable_token_endpoint_is_reported_not_raised_raw(self) -> None:
        with patch("requests.post",
                   side_effect=requests.ConnectionError("no route")):
            with self.assertRaises(oauth.OAuthApiError):
                oauth.refresh_tokens("refresh-0")

    def test_the_refresh_token_s_own_lifetime_is_read_back(self) -> None:
        # The one that ends an account rather than merely ageing its token:
        # past it nothing can be renewed and the user has to sign in again.
        before = time.time()

        with patch("requests.post", return_value=_response(200, json_body={
                **self.TOKEN_RESPONSE, "refresh_token_expires_in": 2592000})):
            tokens = oauth.exchange_code("the-code", "the-state", "verifier")

        self.assertAlmostEqual(tokens.refresh_expires_at,
                               (before + 2592000) * 1000, delta=5000)

    def test_an_unstated_refresh_lifetime_reads_as_unknown_not_expired(self) -> None:
        # Zero has to mean "never said". Treating it as expired would retire a
        # working account and send the user to reconnect it for nothing.
        with patch("requests.post", return_value=_response(
                200, json_body=self.TOKEN_RESPONSE)):
            self.assertEqual(
                oauth.exchange_code("c", "s", "v").refresh_expires_at, 0)

    def test_a_refused_renewal_is_told_apart_from_an_unreachable_one(self) -> None:
        # Opposite meanings for a caller holding a refresh token: one says the
        # credential is finished, the other says nothing at all about it.
        with patch("requests.post", return_value=_response(400, "invalid_grant")):
            with self.assertRaises(oauth.OAuthRefused):
                oauth.refresh_tokens("refresh-0")

        with patch("requests.post", return_value=_response(503, "down")):
            with self.assertRaises(oauth.OAuthApiError) as error:
                oauth.refresh_tokens("refresh-0")
        self.assertNotIsInstance(error.exception, oauth.OAuthRefused)


class ClaudeCodePeepTest(unittest.TestCase):
    CWD = Path("/srv/codee/my_repo")

    def _write(self, config: Path, folder: str, lines: list[dict]) -> None:
        directory = config / "projects" / folder
        directory.mkdir(parents=True)
        (directory / f"{SESSION}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines),
            encoding="utf-8")

    def _assistant(self, *blocks: dict, timestamp: str = "") -> dict:
        return {"type": "assistant", "timestamp": timestamp,
                "message": {"role": "assistant", "content": list(blocks)}}

    def test_reads_the_last_steps_from_the_session_under_its_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            self._write(config, "-srv-codee-my-repo", [
                {"type": "user", "message": {"role": "user",
                                             "content": "/nightly"}},
                self._assistant(
                    {"type": "thinking", "thinking": "", "signature": "s"},
                    {"type": "thinking", "thinking": "Check the logs first."},
                    timestamp="2026-10-01T10:00:00Z"),
                self._assistant({"type": "tool_use", "name": "Bash",
                                 "input": {"command": "tail app.log"}}),
                {"type": "user", "message": {"role": "user", "content": [
                    {"type": "tool_result", "content": "secret output"}]}},
                self._assistant({"type": "text", "text": "Found it."}),
            ])

            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                steps = ClaudeCodeAgent.peep(SESSION, self.CWD)

        self.assertEqual(
            [(step.kind, step.text) for step in steps],
            [("thinking", "Check the logs first."),
             ("tool", "Bash: tail app.log"),
             ("text", "Found it.")])
        self.assertEqual(steps[0].timestamp, "2026-10-01T10:00:00Z")

    def test_keeps_only_the_last_steps_asked_for(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            self._write(config, "-srv-codee-my-repo", [
                self._assistant({"type": "text", "text": f"step {n}"})
                for n in range(15)])

            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                steps = ClaudeCodeAgent.peep(SESSION, self.CWD, 10)

        self.assertEqual([step.text for step in steps],
                         [f"step {n}" for n in range(5, 15)])

    def test_leaves_out_the_note_after_a_stop(self) -> None:
        lines = [self._assistant({"type": "text", "text": text})
                 for text in ("No response requested.", "API Error: 529")]
        for line in lines:
            line["message"]["model"] = "<synthetic>"
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            self._write(config, "-srv-codee-my-repo", lines)
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                steps = ClaudeCodeAgent.peep(SESSION, self.CWD)

        self.assertEqual([step.text for step in steps], ["API Error: 529"])

    def test_finds_the_session_filed_under_another_folder(self) -> None:
        # A long or symlinked cwd is filed under a name Codee can't predict.
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            self._write(config, "-private-srv-codee-my-repo-1a2b", [
                self._assistant({"type": "text", "text": "Hello"})])

            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                steps = ClaudeCodeAgent.peep(SESSION, self.CWD)

        self.assertEqual([step.text for step in steps], ["Hello"])

    def test_has_a_session_once_it_holds_a_message(self) -> None:
        # What the CLI writes before the message, which it can't resume from.
        # The queued prompt shows that text in a message doesn't count.
        start = [{"type": "session-owner"},
                 {"type": "queue-operation", "content": '{"type": "user"}'}]
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                self.assertFalse(ClaudeCodeAgent.has_session(SESSION, self.CWD))
                self._write(config, "-srv-codee-my-repo", start)
                self.assertFalse(ClaudeCodeAgent.has_session(SESSION, self.CWD))
                path = config / "projects/-srv-codee-my-repo" / f"{SESSION}.jsonl"
                with path.open("a", encoding="utf-8") as transcript:
                    transcript.write('{"type":"user","message":{}}\n')
                self.assertTrue(ClaudeCodeAgent.has_session(SESSION, self.CWD))
                for wrong in ("", "other", f"../-srv-codee-my-repo/{SESSION}"):
                    self.assertFalse(
                        ClaudeCodeAgent.has_session(wrong, self.CWD), wrong)

    def test_a_session_not_written_yet_has_no_steps(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: temporary_directory}):
                self.assertEqual(ClaudeCodeAgent.peep(SESSION, self.CWD), [])
                self.assertEqual(
                    ClaudeCodeAgent.peep("../../etc/passwd", self.CWD), [])


class ClaudeCodeContextUsageTest(unittest.TestCase):
    CWD = Path("/srv/codee/my_repo")

    def _usage(self, model: str, input_tokens: int, output_tokens: int = 0,
               **fields) -> dict:
        return {"type": "assistant", **fields,
                "message": {"role": "assistant", "model": model, "content": [],
                            "usage": {"input_tokens": input_tokens,
                                      "cache_creation_input_tokens": 1000,
                                      "cache_read_input_tokens": 40000,
                                      "output_tokens": output_tokens}}}

    def _usage_of(self, *lines: dict) -> object:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            directory = config / "projects" / "-srv-codee-my-repo"
            directory.mkdir(parents=True)
            (directory / f"{SESSION}.jsonl").write_text(
                "".join(json.dumps(line) + "\n" for line in lines),
                encoding="utf-8")
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                return ClaudeCodeAgent.context_usage(SESSION, self.CWD)

    def test_reads_the_last_calls_tokens_and_counts_the_compactions(
            self) -> None:
        usage = self._usage_of(
            self._usage("claude-opus-5-5", 10),
            {"type": "system", "subtype": "compact_boundary",
             "compactMetadata": {"trigger": "auto", "preTokens": 900000}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result",
                 "content": "grep compact_boundary transcript.jsonl"}]}},
            self._usage("claude-opus-5-5", 5, 500),
            self._usage("claude-sonnet-5", 900000, isSidechain=True),
            self._usage("<synthetic>", 0))

        self.assertEqual((usage.tokens, usage.window, usage.compactions),
                         (41505, 1_000_000, 1))

    def test_an_older_model_has_the_narrow_window(self) -> None:
        usage = self._usage_of(self._usage("claude-haiku-4-5", 59000))

        self.assertEqual((usage.tokens, usage.window, usage.compactions),
                         (100000, 200_000, 0))

    def test_a_narrow_model_holding_more_than_it_fits_has_the_wide_one(
            self) -> None:
        usage = self._usage_of(
            self._usage("claude-sonnet-4-5-20250929", 300000))

        self.assertEqual(usage.window, 1_000_000)

    def test_a_session_with_no_model_call_yet_says_nothing(self) -> None:
        self.assertIsNone(self._usage_of(
            {"type": "user", "message": {"role": "user", "content": "/x"}}))
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: temporary_directory}):
                self.assertIsNone(
                    ClaudeCodeAgent.context_usage(SESSION, self.CWD))


class ClaudeCodeRunCostTest(unittest.TestCase):
    CWD = Path("/srv/codee/my_repo")

    def _call(self, message_id: str, at: str, model: str = "claude-opus-5-5",
              **usage: object) -> dict:
        return {"type": "assistant", "timestamp": at,
                "message": {"id": message_id, "model": model,
                            "role": "assistant", "content": [],
                            "usage": usage}}

    def _cost_of(self, lines: list[dict], subagent: list[dict] = (),
                 since: str = "2026-12-22T10:00:00+00:00") -> float | None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = Path(temporary_directory)
            directory = config / "projects" / "-srv-codee-my-repo"
            (directory / SESSION / "subagents").mkdir(parents=True)
            for path, records in (
                    (directory / f"{SESSION}.jsonl", lines),
                    (directory / SESSION / "subagents" / "agent-a.jsonl",
                     subagent)):
                path.write_text("".join(json.dumps(line) + "\n"
                                        for line in records), encoding="utf-8")
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: str(config)}):
                return ClaudeCodeAgent.run_cost(SESSION, self.CWD, since)

    def test_counts_each_call_once_from_the_start_of_the_run(self) -> None:
        call = self._call(
            "msg_1", "2026-12-22T10:00:01.000Z", input_tokens=1_000_000,
            output_tokens=100_000, cache_read_input_tokens=1_000_000,
            cache_creation={"ephemeral_5m_input_tokens": 1_000_000,
                            "ephemeral_1h_input_tokens": 1_000_000})
        cost = self._cost_of([
            # A call of an earlier run in the same session.
            self._call("msg_0", "2026-12-22T09:59:59.000Z",
                       input_tokens=9_000_000),
            # The CLI writes the same call once for each part of the answer.
            call, call,
            self._call("msg_2", "2026-12-22T10:00:02.000Z",
                       model="<synthetic>", input_tokens=9_000_000)],
            subagent=[self._call(
                "msg_3", "2026-12-22T10:00:03.000Z", model="claude-haiku-5-5",
                output_tokens=1_000_000, speed="fast")])

        # input 4 + output 2 + read 0.2 + 5 min write 5 + 1 h write 8,
        # and the fast Haiku subagent 2 * 0.5.
        self.assertAlmostEqual(cost, 19.2 + 1.0)

    def test_a_dated_model_id_finds_its_family(self) -> None:
        cost = self._cost_of([self._call(
            "msg_1", "2026-12-22T10:00:01Z", model="claude-haiku-4-5-20251001",
            input_tokens=1_000_000, cache_creation_input_tokens=1_000_000)])

        self.assertAlmostEqual(cost, 1.0 + 1.25)

    def test_a_model_with_no_price_gives_no_cost(self) -> None:
        self.assertIsNone(self._cost_of([
            self._call("msg_1", "2026-12-22T10:00:01Z", input_tokens=5),
            self._call("msg_2", "2026-12-22T10:00:02Z", model="claude-3-opus",
                       input_tokens=5)]))

    def test_a_session_with_no_transcript_gives_no_cost(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(os.environ,
                            {credentials.CONFIG_DIR_ENV: temporary_directory}):
                self.assertIsNone(ClaudeCodeAgent.run_cost(
                    SESSION, self.CWD, "2026-12-22T10:00:00+00:00"))


class ClaudeCodeDefaultModelTest(unittest.TestCase):
    def test_the_settings_nearest_to_the_project_win(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cwd, home = Path(directory, "project"), Path(directory, "home")
            (cwd / ".claude").mkdir(parents=True)
            home.mkdir()
            with patch.dict(os.environ, {
                    credentials.CONFIG_DIR_ENV: str(home),
                    "ANTHROPIC_MODEL": ""}):
                def default() -> str:
                    return ClaudeCodeAgent.default_model(cwd)

                self.assertEqual(default(), "default")
                (home / "settings.json").write_text('{"model": "opus"}')
                self.assertEqual(default(), "opus")
                project = cwd / ".claude" / "settings.json"
                for broken in ("{", "[]", '{"env": {}}'):
                    project.write_text(broken)
                    self.assertEqual(default(), "opus", broken)
                project.write_text('{"model": "sonnet"}')
                self.assertEqual(default(), "sonnet")
                (cwd / ".claude" / "settings.local.json").write_text(
                    '{"model": "haiku"}')
                self.assertEqual(default(), "haiku")
                os.environ["ANTHROPIC_MODEL"] = "opus"
                self.assertEqual(default(), "")
