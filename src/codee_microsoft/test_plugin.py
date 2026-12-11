import base64
import hashlib
import json
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from codee.lib.plugins import SIGN_IN_PLUGIN
from codee_microsoft import plugin as microsoft
from codee_microsoft.plugin import MicrosoftPlugin
from codee_plugin_abstract.plugin import SignInError, SignInSetupError

TENANT = "11111111-2222-3333-4444-55555555abcd"
OTHER = "99999999-8888-7777-6666-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "the~secret"
# As an admin can paste them.
SETTINGS = {"tenant_id": f" {TENANT.upper()} ", "client_id": CLIENT.upper(),
            "client_secret": f"{SECRET}\n"}
REDIRECT = "https://codee.example.com/api/oauth/plugins/microsoft/callback"
ISSUER = "https://login.microsoftonline.com/{}/v2.0"
STS = "https://sts.windows.net/{}/"


def answer(body: object, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    text = body if isinstance(body, str) else json.dumps(body)
    response._content = text.encode()
    return response


def id_token(**claims: object) -> str:
    """A token of Anna, a member. A claim with the value None is not there."""
    claims = {"aud": CLIENT, "iss": ISSUER.format(TENANT), "tid": TENANT,
              "exp": time.time() + 3600, "email": "Anna.Smith@contoso.com",
              "preferred_username": "Anna@contoso.com"} | claims
    present = {key: value for key, value in claims.items() if value is not None}
    payload = base64.urlsafe_b64encode(json.dumps(present).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


class MicrosoftCase(unittest.TestCase):
    def complete(self, result: object) -> str:
        """Finish a sign-in. ``result``: what the token endpoint does."""
        with patch.object(microsoft.requests, "post",
                          side_effect=[result]) as self.post:
            return MicrosoftPlugin().complete_sign_in(
                SETTINGS, REDIRECT, "the-code", "the-verifier")

    def refused(self, result: object) -> SignInError:
        with self.assertRaises(SignInError) as raised:
            self.complete(result)
        return raised.exception


class AccountTest(MicrosoftCase):
    def test_members_come_in(self) -> None:
        for name, claims, email in (
            ("no idp", {}, "anna.smith@contoso.com"),
            ("own tenant, form of iss", {"idp": ISSUER.format(TENANT)},
             "anna.smith@contoso.com"),
            ("own tenant, sts form", {"idp": STS.format(TENANT)},
             "anna.smith@contoso.com"),
            ("acct of a member", {"acct": 0}, "anna.smith@contoso.com"),
            ("no email", {"email": None}, "anna@contoso.com"),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self.complete(answer({"id_token": id_token(**claims)})), email)

    def test_all_others_stay_out(self) -> None:
        for name, claims, text in (
            ("guest, other organization", {"idp": STS.format(OTHER)},
             microsoft.GUEST),
            ("guest, personal account", {"idp": "live.com"}, microsoft.GUEST),
            ("guest, code by email", {"idp": "mail"}, microsoft.GUEST),
            ("guest, acct", {"acct": 1}, microsoft.GUEST),
            ("guest, acct as text", {"acct": "1"}, microsoft.GUEST),
            ("other tenant", {"tid": OTHER, "iss": ISSUER.format(OTHER)},
             microsoft.OTHER_ORGANIZATION),
            ("other tid", {"tid": OTHER}, microsoft.OTHER_ORGANIZATION),
            ("other iss", {"iss": ISSUER.format(OTHER)},
             microsoft.OTHER_ORGANIZATION),
            ("token of a different app", {"aud": OTHER},
             microsoft.OTHER_ORGANIZATION),
            ("expired", {"exp": time.time() - 1}, microsoft.OTHER_ORGANIZATION),
            ("no exp", {"exp": None}, microsoft.OTHER_ORGANIZATION),
            ("no email and no user name",
             {"email": None, "preferred_username": None}, microsoft.NO_EMAIL),
        ):
            with self.subTest(name):
                error = self.refused(answer({"id_token": id_token(**claims)}))
                self.assertEqual(str(error), text)
                self.assertNotIsInstance(error, SignInSetupError)


class ErrorTest(MicrosoftCase):
    def test_errors_of_the_token_endpoint(self) -> None:
        for description, text, setup in (
            ("AADSTS7000215: Invalid client secret provided.",
             "Microsoft did not accept the client secret of Codee. Copy its "
             "Value, not the Secret ID.", True),
            ("AADSTS7000222: The provided client secret keys are expired.",
             "The client secret of Codee has expired. Make a new one in Microsoft "
             "Entra and save it in the plugin settings.", True),
            ("AADSTS70008: The code has expired.",
             "AADSTS70008: The code has expired.", False),
        ):
            with self.subTest(description):
                error = self.refused(answer(
                    {"error": "invalid", "error_description":
                     description + "\r\nTrace ID: 1"}, 401))
                self.assertEqual(str(error), text)
                self.assertEqual(isinstance(error, SignInSetupError), setup)

    def test_microsoft_does_not_answer(self) -> None:
        for result in (requests.ConnectionError("no network"),
                       requests.Timeout("too slow"),
                       answer("<html>Bad gateway</html>", 502),
                       answer({"error": "temporarily_unavailable"}, 503)):
            with self.subTest(result=result):
                self.assertEqual(str(self.refused(result)), microsoft.UNREACHABLE)

    def test_microsoft_sends_the_user_back_with_an_error(self) -> None:
        for description, text in (
            ("AADSTS65004: User declined to consent.\r\nTrace ID: 1",
             "Codee needs your name and email to sign you in. Sign in again and "
             "select Accept."),
            ("AADSTS90094: The grant requires admin permission.\r\nTrace ID: 1",
             "Your organization must approve this app first. Ask your Microsoft "
             "admin."),
            ("AADSTS50105: The user is not assigned.\r\nTrace ID: 1",
             "AADSTS50105: The user is not assigned."),
            ("AADSTS9002313: Invalid request. Request is malformed or invalid. "
             "Trace ID: e43da4fc Correlation ID: 57673d90 Timestamp: 2026-12-10 "
             "17:53:59Z",
             "AADSTS9002313: Invalid request. Request is malformed or invalid."),
            ("access_denied", "access_denied"),
        ):
            with self.subTest(description):
                self.assertEqual(MicrosoftPlugin().refusal(description), text)


class RequestTest(MicrosoftCase):
    def test_the_address_of_the_sign_in(self) -> None:
        url = urlsplit(MicrosoftPlugin().sign_in_url(
            SETTINGS, REDIRECT, "the-state", "the-verifier"))
        self.assertEqual(
            f"{url.scheme}://{url.netloc}{url.path}",
            f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize")
        digest = hashlib.sha256(b"the-verifier").digest()
        # All parameters: the secret and the verifier are not there.
        self.assertEqual(
            {key: value for key, [value] in parse_qs(url.query).items()},
            {"client_id": CLIENT, "response_type": "code",
             "redirect_uri": REDIRECT, "response_mode": "query",
             "scope": "openid profile email", "state": "the-state",
             "code_challenge":
                 base64.urlsafe_b64encode(digest).decode().rstrip("="),
             "code_challenge_method": "S256"})

    def test_the_secret_goes_only_in_the_body(self) -> None:
        self.complete(answer({"id_token": id_token()}))
        [url], options = self.post.call_args
        self.assertEqual(
            url, f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token")
        self.assertEqual(set(options), {"data", "timeout"})
        self.assertEqual(options["data"], {
            "grant_type": "authorization_code", "code": "the-code",
            "redirect_uri": REDIRECT, "code_verifier": "the-verifier",
            "client_id": CLIENT, "client_secret": SECRET})

    def test_values_that_are_not_correct(self) -> None:
        empty = "Fill in the tenant ID, client ID and client secret first."
        for change, text in (
            ({"tenant_id": ""}, empty), ({"client_id": " "}, empty),
            ({"client_secret": ""}, empty),
            ({"tenant_id": "contoso.com"},
             "The tenant ID is not correct. Copy Directory (tenant) ID from the "
             "app's Overview."),
            ({"tenant_id": f"{TENANT}/../common"},
             "The tenant ID is not correct. Copy Directory (tenant) ID from the "
             "app's Overview."),
            ({"client_id": "Codee"},
             "The client ID is not correct. Copy Application (client) ID from the "
             "app's Overview."),
        ):
            with self.subTest(change):
                with self.assertRaises(SignInError) as raised:
                    MicrosoftPlugin().sign_in_url(
                        SETTINGS | change, REDIRECT, "s", "v")
                self.assertEqual(str(raised.exception), text)
        with self.assertRaises(SignInError):
            MicrosoftPlugin().sign_in_url({}, REDIRECT, "s", "v")


class PluginTest(unittest.TestCase):
    def test_off_until_an_admin_turns_it_on(self) -> None:
        self.assertFalse(MicrosoftPlugin.ENABLED_BY_DEFAULT)

    def test_the_check_knows_the_name(self) -> None:
        # With a different name, Codee would be open when the plugin does not load.
        self.assertEqual(MicrosoftPlugin.NAME, SIGN_IN_PLUGIN)
