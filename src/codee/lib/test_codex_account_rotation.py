import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from codee_agent_codex import auth
from codee_main_context.context import CodeeMainContext, Settings, save_settings

from codee.lib import codex_account_rotation
from codee.lib.codex_account_rotation import CodexAccountRotation
from codee_database import codex_accounts

DAY_MS = 24 * 60 * 60 * 1000
FREE = auth.Usage(limited=False, session_percent=10.0, weekly_percent=20.0)
SPENT = auth.Usage(limited=True, reason="session at 100%",
                   session_percent=100.0, weekly_percent=60.0)


def _jwt(claims: dict) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(
            json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def _id_token(email: str, account_id: str) -> str:
    return _jwt({"email": email, auth.AUTH_CLAIM: {
        "chatgpt_account_id": account_id, "chatgpt_plan_type": "pro"}})


def _access_token(name: str, expires_in_ms: int) -> str:
    return _jwt({"name": name,
                 "exp": int((time.time() * 1000 + expires_in_ms) / 1000)})


class ReadTest(unittest.TestCase):
    def test_usage_window_full_is_limited(self) -> None:
        usage = auth.read_usage({"rate_limit": {
            "allowed": True, "limit_reached": False,
            "primary_window": {"used_percent": 100, "reset_at": 1800000000},
            "secondary_window": {"used_percent": 42}}})
        self.assertTrue(usage.limited)
        self.assertEqual(usage.session_percent, 100.0)
        self.assertEqual(usage.weekly_percent, 42.0)
        self.assertTrue(usage.session_resets.startswith("2027-01-15"))

    def test_limit_reached_flag_is_limited(self) -> None:
        self.assertTrue(auth.read_usage(
            {"rate_limit": {"limit_reached": True}}).limited)

    def test_missing_windows_are_not_limited(self) -> None:
        usage = auth.read_usage({"plan_type": "pro"})
        self.assertFalse(usage.limited)
        self.assertEqual(usage.session_percent, -1.0)

    def test_split_callback(self) -> None:
        self.assertEqual(auth.split_callback(
            " http://localhost:1455/auth/callback?code=abc&scope=x&state=st "),
            ("abc", "st"))
        self.assertEqual(auth.split_callback("abc"), ("abc", ""))

    def test_tokens_name_the_account(self) -> None:
        tokens = auth.tokens_from({
            "id_token": _id_token("a@example.com", "acc-a"),
            "access_token": _access_token("a", DAY_MS),
            "refresh_token": "r"})
        self.assertEqual((tokens.email, tokens.account_id, tokens.plan),
                         ("a@example.com", "acc-a", "pro"))
        self.assertGreater(tokens.expires_at, time.time() * 1000)


class RotationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name) / "data"
        self.data_dir.mkdir()
        codex_home = Path(temporary.name) / "codex"
        environment = patch.dict(os.environ, {"CODEX_HOME": str(codex_home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.auth_file = codex_home / "auth.json"
        self.context = CodeeMainContext(data_dir=self.data_dir)
        save_settings(self.data_dir, Settings(codex_rotate_accounts=True))
        refresh = patch.object(auth, "refresh_tokens",
                               side_effect=AssertionError("unexpected refresh"))
        self.refresh = refresh.start()
        self.addCleanup(refresh.stop)

    def _connect(self, name: str, expires_in_ms: int = 5 * DAY_MS) -> int:
        tokens = auth.tokens_from({
            "id_token": _id_token(f"{name}@example.com", f"acc-{name}"),
            "access_token": _access_token(name, expires_in_ms),
            "refresh_token": f"refresh-{name}"})
        return codex_accounts.add_account(
            tokens.email, tokens.account_id, tokens.plan, tokens.id_token,
            tokens.access_token, tokens.refresh_token, tokens.expires_at,
            self.context)

    def _tick(self, *usage) -> None:
        with patch.object(auth, "fetch_usage", side_effect=list(usage)):
            CodexAccountRotation(self.context).tick()

    def _signed_in_as(self) -> str:
        return auth.read_auth().email

    def test_off_leaves_auth_file_alone(self) -> None:
        save_settings(self.data_dir, Settings(codex_rotate_accounts=False))
        self._connect("a")
        self._tick()
        self.assertFalse(self.auth_file.exists())

    def test_first_check_signs_in_the_first_account(self) -> None:
        first = self._connect("a")
        self._connect("b")
        self._tick(FREE)
        self.assertEqual(self._signed_in_as(), "a@example.com")
        self.assertEqual(codex_accounts.current_account_id(self.context), first)
        data = json.loads(self.auth_file.read_text())
        self.assertEqual(data["auth_mode"], "chatgpt")
        self.assertEqual(data["tokens"]["account_id"], "acc-a")
        self.assertEqual(oct(self.auth_file.stat().st_mode & 0o777), "0o600")

    def test_spent_account_moves_to_the_next(self) -> None:
        self._connect("a")
        second = self._connect("b")
        self._tick(SPENT, FREE)
        self.assertEqual(self._signed_in_as(), "b@example.com")
        self.assertEqual(codex_accounts.current_account_id(self.context), second)

    def test_rotation_wraps_round_and_skips_spent(self) -> None:
        first = self._connect("a")
        self._connect("b")
        third = self._connect("c")
        codex_accounts.set_current_account(third, self.context)
        # c spent, a (wrap) spent, b free.
        self._tick(SPENT, SPENT, FREE)
        self.assertEqual(self._signed_in_as(), "b@example.com")
        self.assertNotEqual(codex_accounts.current_account_id(self.context), first)

    def test_all_spent_stays(self) -> None:
        first = self._connect("a")
        self._connect("b")
        self._tick(SPENT, SPENT)
        self.assertEqual(self._signed_in_as(), "a@example.com")
        self.assertEqual(codex_accounts.current_account_id(self.context), first)

    def test_tokens_codex_renewed_are_adopted(self) -> None:
        first = self._connect("a", expires_in_ms=DAY_MS)
        renewed = auth.Tokens(
            id_token=_id_token("a@example.com", "acc-a"),
            access_token=_access_token("a-renewed", 10 * DAY_MS),
            refresh_token="refresh-a-renewed", account_id="acc-a")
        auth.write_auth(renewed)
        self._tick(FREE)
        stored = codex_accounts.accounts(self.context)[0]
        self.assertEqual(stored.id, first)
        self.assertEqual(stored.refresh_token, "refresh-a-renewed")
        self.assertEqual(auth.read_auth().access_token, renewed.access_token)

    def test_refused_refresh_retires_and_rotates(self) -> None:
        self._connect("a", expires_in_ms=60 * 1000)  # near its end
        second = self._connect("b")
        self.refresh.side_effect = auth.CodexAuthRefused("HTTP 401")
        self._tick(FREE)
        accounts = codex_accounts.accounts(self.context)
        self.assertTrue(accounts[0].needs_reconnect)
        self.assertEqual(codex_accounts.current_account_id(self.context), second)
        self.assertEqual(self._signed_in_as(), "b@example.com")

    def test_lost_renewal_race_keeps_the_account(self) -> None:
        # Two callers read the row, both renew the single-use refresh token.
        self._connect("a", expires_in_ms=60 * 1000)  # near its end
        used = set()

        def refresh(token):
            if token in used:
                raise auth.CodexAuthRefused("HTTP 401: refresh_token_reused")
            used.add(token)
            return {"access_token": _access_token("a2", 10 * DAY_MS),
                    "refresh_token": "refresh-a2"}
        self.refresh.side_effect = refresh
        first_copy, second_copy = (codex_accounts.accounts(self.context)[0]
                                   for _ in range(2))
        codex_account_rotation.ensure_fresh(first_copy, self.context)
        result = codex_account_rotation.ensure_fresh(second_copy, self.context)
        stored = codex_accounts.accounts(self.context)[0]
        self.assertFalse(stored.needs_reconnect)
        self.assertFalse(result.needs_reconnect)
        self.assertEqual(stored.refresh_token, "refresh-a2")
        self.assertEqual(result.refresh_token, "refresh-a2")

    def test_reconnect_renews_the_existing_row(self) -> None:
        first = self._connect("a")
        self._connect("b")
        codex_accounts.retire_account(first, self.context)
        again = self._connect("a")
        accounts = codex_accounts.accounts(self.context)
        self.assertEqual(again, first)
        self.assertEqual(len(accounts), 2)
        self.assertFalse(accounts[0].needs_reconnect)

    def test_auth_file_keeps_the_token_time(self) -> None:
        self._connect("a")
        account = codex_accounts.accounts(self.context)[0]
        codex_account_rotation.sign_in(account.id, self.context)
        written = json.loads(self.auth_file.read_text())["last_refresh"]
        expected = time.strftime("%Y-%m-%dT%H:%M:%S",
                                 time.gmtime(account.refreshed_at / 1000))
        self.assertTrue(written.startswith(expected), written)

    def test_idle_account_is_renewed(self) -> None:
        self._connect("a", expires_in_ms=20 * DAY_MS)
        second = self._connect("b", expires_in_ms=20 * DAY_MS)
        with patch.object(auth, "now_ms",
                          return_value=int(time.time() * 1000) + 6 * DAY_MS):
            self.refresh.side_effect = None
            self.refresh.return_value = {
                "access_token": _access_token("b2", 10 * DAY_MS),
                "refresh_token": "refresh-b2"}
            self._tick(FREE)
        self.refresh.assert_called_once_with("refresh-b")
        stored = {row.id: row for row in codex_accounts.accounts(self.context)}
        self.assertEqual(stored[second].refresh_token, "refresh-b2")

    def test_set_current_by_hand(self) -> None:
        self._connect("a")
        second = self._connect("b")
        account = codex_account_rotation.sign_in(second, self.context)
        codex_accounts.set_current_account(account.id, self.context)
        self.assertEqual(self._signed_in_as(), "b@example.com")
        self._tick(FREE)
        self.assertEqual(self._signed_in_as(), "b@example.com")


if __name__ == "__main__":
    unittest.main()
