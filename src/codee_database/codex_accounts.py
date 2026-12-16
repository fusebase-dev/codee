"""SQLite storage for the ChatGPT accounts Codee rotates Codex between.

Same reasons as :mod:`codee_database.claude_code_accounts`: the tokens are
long-lived credentials, so they are not in ``settings.json``, and the current
account lives here too so a settings save cannot put a spent account back.
Calls raise rather than swallow errors.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone

from codee_main_context.context import CodeeMainContext

from codee_database.database import get_db_connection

_COLUMNS = ("id", "label", "chatgpt_account_id", "plan", "id_token",
            "access_token", "refresh_token", "expires_at", "refreshed_at",
            "retired_at", "position", "connected_at")
_CURRENT_ROW = 1


@dataclass(frozen=True)
class Account:
    id: int
    # The email from the id_token.
    label: str
    # The ChatGPT workspace the tokens are for (the ChatGPT-Account-Id header).
    chatgpt_account_id: str
    plan: str
    id_token: str
    access_token: str
    refresh_token: str
    # Access token expiry, milliseconds since the epoch. 0 = unknown.
    expires_at: int = 0
    # Last sign-in or renewal, milliseconds since the epoch.
    refreshed_at: int = 0
    # When OpenAI refused the refresh token. Not 0 = the user must sign in again.
    retired_at: int = 0
    position: int = 0
    connected_at: str = ""

    @property
    def needs_reconnect(self) -> bool:
        return bool(self.retired_at)


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def init(main_context: CodeeMainContext) -> None:
    with closing(get_db_connection(main_context)) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS codex_account (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL DEFAULT '',
                chatgpt_account_id TEXT NOT NULL DEFAULT '',
                plan TEXT NOT NULL DEFAULT '',
                id_token TEXT NOT NULL DEFAULT '',
                access_token TEXT NOT NULL,
                refresh_token TEXT NOT NULL DEFAULT '',
                expires_at INTEGER NOT NULL DEFAULT 0,
                refreshed_at INTEGER NOT NULL DEFAULT 0,
                retired_at INTEGER NOT NULL DEFAULT 0,
                position INTEGER NOT NULL DEFAULT 0,
                connected_at TEXT NOT NULL
            )""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS codex_current_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                account_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )""")


def accounts(main_context: CodeeMainContext) -> list[Account]:
    """Every connected account, in rotation order (the order connected)."""
    init(main_context)
    with closing(get_db_connection(main_context)) as conn:
        rows = conn.execute(f"SELECT {', '.join(_COLUMNS)} FROM codex_account"
                            " ORDER BY position, id").fetchall()
    return [Account(**dict(zip(_COLUMNS, row))) for row in rows]


def add_account(label: str, chatgpt_account_id: str, plan: str,
                id_token: str, access_token: str, refresh_token: str,
                expires_at: int, main_context: CodeeMainContext) -> int:
    """Store a sign-in. A reconnect of a known account (same ChatGPT account
    id and email) renews that row and keeps its place, so there is never a
    second row for one account."""
    for account in accounts(main_context):
        if (account.chatgpt_account_id == chatgpt_account_id
                and account.label == label):
            update_tokens(account.id, id_token, access_token, refresh_token,
                          expires_at, main_context)
            return account.id
    init(main_context)
    with closing(get_db_connection(main_context)) as conn, conn:
        last = conn.execute(
            "SELECT COALESCE(MAX(position), -1) FROM codex_account").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO codex_account (label, chatgpt_account_id, plan,"
            " id_token, access_token, refresh_token, expires_at, refreshed_at,"
            " position, connected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (label, chatgpt_account_id, plan, id_token, access_token,
             refresh_token, expires_at, _now_ms(), last + 1,
             datetime.now(timezone.utc).isoformat()))
    return int(cursor.lastrowid)


def update_tokens(account_id: int, id_token: str, access_token: str,
                  refresh_token: str, expires_at: int,
                  main_context: CodeeMainContext) -> None:
    init(main_context)
    with closing(get_db_connection(main_context)) as conn, conn:
        conn.execute(
            "UPDATE codex_account SET id_token = ?, access_token = ?,"
            " refresh_token = ?, expires_at = ?, refreshed_at = ?,"
            " retired_at = 0 WHERE id = ?",
            (id_token, access_token, refresh_token, expires_at, _now_ms(),
             account_id))


def retire_account(account_id: int, main_context: CodeeMainContext) -> None:
    """Mark the account as not renewable. The row stays, so the page shows it."""
    init(main_context)
    with closing(get_db_connection(main_context)) as conn, conn:
        conn.execute("UPDATE codex_account SET retired_at = ? WHERE id = ?",
                     (_now_ms(), account_id))


def remove_account(account_id: int, main_context: CodeeMainContext) -> None:
    init(main_context)
    with closing(get_db_connection(main_context)) as conn, conn:
        conn.execute("DELETE FROM codex_account WHERE id = ?", (account_id,))
        conn.execute("DELETE FROM codex_current_account WHERE account_id = ?",
                     (account_id,))


def current_account_id(main_context: CodeeMainContext) -> int:
    """The account in use, or 0 when none is chosen yet."""
    init(main_context)
    with closing(get_db_connection(main_context)) as conn:
        row = conn.execute(
            "SELECT account_id FROM codex_current_account WHERE id = ?",
            (_CURRENT_ROW,)).fetchone()
    return int(row[0]) if row else 0


def set_current_account(account_id: int,
                        main_context: CodeeMainContext) -> None:
    init(main_context)
    with closing(get_db_connection(main_context)) as conn, conn:
        conn.execute(
            "INSERT INTO codex_current_account (id, account_id, updated_at)"
            " VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET"
            " account_id = excluded.account_id,"
            " updated_at = excluded.updated_at",
            (_CURRENT_ROW, account_id, datetime.now(timezone.utc).isoformat()))


def clear_current_account(main_context: CodeeMainContext) -> None:
    init(main_context)
    with closing(get_db_connection(main_context)) as conn, conn:
        conn.execute("DELETE FROM codex_current_account WHERE id = ?",
                     (_CURRENT_ROW,))
