"""Moving Codex onto the next ChatGPT account when the current one is spent.

The Codex counterpart of :mod:`codee.lib.claude_key_rotation`, smaller because
the auth.json file names its own account (the id_token holds the email and the
ChatGPT account id), so no request is needed to find whose tokens it holds.

Every 5 minutes, when the "codex_rotate_accounts" setting is on:

1. Tokens Codex renewed by itself are copied from auth.json into SQLite. A
   refresh token is single-use, so the old copy in SQLite is now dead.
2. The current account is written into auth.json (renewed first if its access
   token is near its end).
3. Accounts that wait their turn are renewed every 5 days, so they do not
   expire.
4. When the usage endpoint says a window is full, the next account with
   allowance (in list order, wrapping round) becomes current.

With the setting off, nothing here touches auth.json.
"""
import threading
import time
from dataclasses import replace

from codee_agent_codex import auth
from codee_main_context.context import CodeeMainContext, load_settings
from codee_main_context.logging import get_logger

from codee_database import codex_accounts
from codee_database.codex_accounts import Account

log = get_logger(__name__)

CHECK_INTERVAL = 300  # 5 minutes
# Renew an access token this long before it ends. Codex tokens last ~10 days.
REFRESH_MARGIN_MS = 60 * 60 * 1000
# Renew a waiting account this often, so its refresh token stays alive.
IDLE_REFRESH_MS = 5 * 24 * 60 * 60 * 1000
THREAD_NAME = "codex-account-rotation"


class SignInFailed(Exception):
    """The account cannot be used: it must be connected again."""


def describe(account: Account) -> str:
    return account.label or f"account {account.id}"


def ensure_fresh(account: Account, main_context: CodeeMainContext,
                 force: bool = False) -> Account:
    """The account with an access token that is good for a while yet.

    A refused renewal retires the account. A renewal that could not be made
    keeps the old token: it may still work.
    """
    if not account.refresh_token or account.needs_reconnect:
        return account
    if not force and (not account.expires_at or account.expires_at
                      - auth.now_ms() > REFRESH_MARGIN_MS):
        return account
    try:
        fresh = auth.refresh_tokens(account.refresh_token)
    except auth.CodexAuthRefused as error:
        # A refresh token is single-use. Another caller (the admin process,
        # Codex itself) may have renewed it first: then the stored row holds
        # the new token and the account is good.
        adopt_file_tokens(main_context)
        stored = next((row for row in codex_accounts.accounts(main_context)
                       if row.id == account.id), None)
        if stored and stored.refresh_token != account.refresh_token:
            log.debug("Codex account %s was renewed by another caller.",
                      describe(account))
            return stored
        log.warning("Codex account %s can no longer be renewed and must be "
                    "connected again: %s", describe(account), error)
        codex_accounts.retire_account(account.id, main_context)
        return replace(account, retired_at=auth.now_ms())
    except auth.CodexAuthError as error:
        log.warning("Could not renew Codex account %s: %s",
                    describe(account), error)
        return account
    tokens = auth.tokens_from({
        "id_token": fresh.get("id_token", account.id_token),
        "access_token": fresh.get("access_token", account.access_token),
        "refresh_token": fresh.get("refresh_token", account.refresh_token),
        "account_id": account.chatgpt_account_id})
    codex_accounts.update_tokens(account.id, tokens.id_token,
                                 tokens.access_token, tokens.refresh_token,
                                 tokens.expires_at, main_context)
    log.debug("Renewed Codex account %s.", describe(account))
    return replace(account, id_token=tokens.id_token,
                   access_token=tokens.access_token,
                   refresh_token=tokens.refresh_token,
                   expires_at=tokens.expires_at, refreshed_at=auth.now_ms())


def adopt_file_tokens(main_context: CodeeMainContext) -> None:
    """Copy tokens Codex renewed by itself from auth.json into SQLite.

    The file belongs to a connected account when the ChatGPT account id and the
    email agree. Its tokens are newer when their access token ends later.
    """
    stored = auth.read_auth()
    if not stored.refresh_token or not stored.account_id:
        return
    for account in codex_accounts.accounts(main_context):
        if (account.chatgpt_account_id == stored.account_id
                and account.label == stored.email
                and stored.expires_at > account.expires_at):
            log.debug("Adopting the tokens Codex renewed for %s.",
                      describe(account))
            codex_accounts.update_tokens(
                account.id, stored.id_token, stored.access_token,
                stored.refresh_token, stored.expires_at, main_context)
            return


def sign_in(account_id: int, main_context: CodeeMainContext) -> Account:
    """Write one account into auth.json, renewed if necessary.

    Raises :class:`SignInFailed` when the account must be connected again.
    """
    adopt_file_tokens(main_context)
    account = next((row for row in codex_accounts.accounts(main_context)
                    if row.id == account_id), None)
    if account is None:
        raise SignInFailed(f"account {account_id} is no longer connected")
    account = ensure_fresh(account, main_context)
    if account.needs_reconnect:
        raise SignInFailed(f"{describe(account)} must be connected again")
    if auth.read_auth().access_token != account.access_token:
        auth.write_auth(auth.Tokens(
            id_token=account.id_token, access_token=account.access_token,
            refresh_token=account.refresh_token,
            account_id=account.chatgpt_account_id),
            refreshed_at_ms=account.refreshed_at)
        log.info("Codex is now signed in as %s.", describe(account))
    return account


class CodexAccountRotation:
    def __init__(self, main_context: CodeeMainContext,
                 interval: int = CHECK_INTERVAL) -> None:
        self._context = main_context
        self._interval = interval

    def tick(self) -> None:
        if not load_settings(self._context.data_dir).codex_rotate_accounts:
            return
        accounts = codex_accounts.accounts(self._context)
        if not accounts:
            log.debug("Codex account rotation is on but no accounts are "
                      "connected.")
            return

        current_id = codex_accounts.current_account_id(self._context)
        current = next((row for row in accounts if row.id == current_id),
                       accounts[0])
        if current.id != current_id:
            codex_accounts.set_current_account(current.id, self._context)

        try:
            current = sign_in(current.id, self._context)
        except SignInFailed as error:
            log.warning("Codex: %s; rotating.", error)
            self._rotate(accounts, current)
            return

        self._renew_idle(accounts, current)

        try:
            usage = auth.fetch_usage(current.access_token,
                                     current.chatgpt_account_id)
        except auth.UsageUnavailable as error:
            # An unanswered question is no reason to leave a working account.
            log.warning("Could not read Codex usage, keeping %s: %s",
                        describe(current), error)
            return
        if usage.limited:
            log.info("Codex account %s has hit its limit (%s); rotating.",
                     describe(current), usage.reason)
            self._rotate(accounts, current)

    def _renew_idle(self, accounts: list[Account], current: Account) -> None:
        for account in accounts:
            if (account.id != current.id and not account.needs_reconnect
                    and auth.now_ms() - account.refreshed_at >= IDLE_REFRESH_MS):
                ensure_fresh(account, self._context, force=True)

    def _rotate(self, accounts: list[Account], current: Account) -> None:
        """Switch to the next account with allowance, wrapping round.

        An account whose usage cannot be read is taken: the current one is
        known to be spent, and the next check moves on again if necessary.
        """
        start = [row.id for row in accounts].index(current.id) + 1
        for offset in range(len(accounts) - 1):
            candidate = accounts[(start + offset) % len(accounts)]
            candidate = ensure_fresh(candidate, self._context)
            if candidate.needs_reconnect:
                continue
            try:
                usage = auth.fetch_usage(candidate.access_token,
                                         candidate.chatgpt_account_id)
                if usage.limited:
                    continue
            except auth.UsageUnavailable:
                pass
            try:
                sign_in(candidate.id, self._context)
            except SignInFailed:
                continue
            codex_accounts.set_current_account(candidate.id, self._context)
            log.info("Codex moved from %s to %s.", describe(current),
                     describe(candidate))
            return
        log.warning("Every connected Codex account is at its limit or must "
                    "be connected again; staying on %s.", describe(current))

    def run_forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as error:  # noqa: BLE001 - a dead thread rotates nothing
                log.error("Codex account rotation check failed: %s", error,
                          exc_info=True)
            time.sleep(self._interval)


def start(main_context: CodeeMainContext,
          interval: int = CHECK_INTERVAL) -> threading.Thread:
    """Run the checks on a daemon thread of their own."""
    thread = threading.Thread(
        target=CodexAccountRotation(main_context, interval).run_forever,
        name=THREAD_NAME, daemon=True)
    thread.start()
    return thread
