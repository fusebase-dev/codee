"""SQLite storage for the remote MCP servers people add on the Integrations page.

What signs a request in (OAuth tokens, a client secret, an API key) is one
encrypted JSON object per server. The key is in its own file, so a copy of
``codee.db`` alone does not give access to the servers. Calls raise rather than
swallow errors, except for a secret that cannot be decrypted: that one reads as
empty, which the page shows as "Sign-in needed".
"""
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken

from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext
from codee_main_context.logging import get_logger

log = get_logger(__name__)

KEY_FILE = "mcp-secret.key"

OAUTH = "oauth"
HEADER = "header"
NO_AUTH = "none"

_COLUMNS = "id, name, url, auth, enabled, completed_sign_in, secret"


@dataclass(frozen=True)
class CustomMcpServer:
    id: int
    name: str
    url: str
    auth: str
    enabled: bool
    # The number of the newest sign-in that was completed, 0 if none. Not in the
    # secret: it must stay when the tokens are removed, see complete_sign_in.
    completed_sign_in: int
    # The stored text. It is different after each write, so it also says
    # whether somebody else changed the secret. Not in repr: that goes to logs.
    sealed: str = field(repr=False)
    secret: dict = field(repr=False)

    @property
    def has_token(self) -> bool:
        return bool(self.secret.get("access_token"))

    @property
    def token_is_over(self) -> bool:
        ends = self.secret.get("expires_at")
        return bool(ends and ends <= time.time())

    @property
    def needs_sign_in(self) -> bool:
        """The stored secret is missing or over, or its last renewal failed.

        After a failed renewal the tokens stay: a run still gets a token that
        has time left, and the next run tries the renewal again.
        """
        if self.auth == HEADER:
            return not self.secret.get("value")
        if self.auth != OAUTH:
            return False
        if not self.has_token or self.secret.get("renewal_failed"):
            return True
        return self.token_is_over and not self.secret.get("refresh_token")


def _cipher(context: CodeeMainContext) -> Fernet:
    path = context.data_dir / KEY_FILE
    if not path.exists():
        temp = path.with_name(f".{KEY_FILE}.{uuid.uuid4()}.tmp")
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(Fernet.generate_key())
            # Not a rename: the admin UI and the executor can both be here,
            # and the second one must take the key of the first.
            os.link(temp, path)
        except FileExistsError:
            pass
        finally:
            temp.unlink()
    return Fernet(path.read_bytes())


def seal(context: CodeeMainContext, value: dict) -> str:
    return _cipher(context).encrypt(json.dumps(value).encode()).decode()


def unseal(context: CodeeMainContext, sealed: str) -> dict:
    try:
        return json.loads(_cipher(context).decrypt(sealed.encode()))
    except InvalidToken:
        log.error("A stored MCP secret does not fit the key in %s.", KEY_FILE)
        return {}


def init(context: CodeeMainContext) -> None:
    with closing(get_db_connection(context)) as conn, conn:
        # AUTOINCREMENT: a late sign-in for a deleted server must not find a
        # new server with the same id.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS custom_mcp_server (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                url TEXT NOT NULL,
                auth TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                secret TEXT NOT NULL,
                sign_ins INTEGER NOT NULL DEFAULT 0,
                completed_sign_in INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )""")


def servers(context: CodeeMainContext) -> list[CustomMcpServer]:
    init(context)
    with closing(get_db_connection(context)) as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM custom_mcp_server"
                            " ORDER BY id").fetchall()
    return [_server(context, row) for row in rows]


def get(context: CodeeMainContext, server_id: int) -> CustomMcpServer | None:
    init(context)
    with closing(get_db_connection(context)) as conn:
        row = conn.execute(f"SELECT {_COLUMNS} FROM custom_mcp_server"
                           " WHERE id = ?", (server_id,)).fetchone()
    return _server(context, row) if row else None


def _server(context: CodeeMainContext, row: tuple) -> CustomMcpServer:
    server_id, name, url, auth, enabled, completed_sign_in, sealed = row
    return CustomMcpServer(server_id, name, url, auth, bool(enabled),
                           completed_sign_in, sealed, unseal(context, sealed))


def add(context: CodeeMainContext, name: str, url: str, auth: str,
        secret: dict) -> int:
    """Returns the id. Raises ValueError when another server has the name."""
    init(context)
    with _unique(name), closing(get_db_connection(context)) as conn, conn:
        return int(conn.execute(
            "INSERT INTO custom_mcp_server (name, url, auth, secret, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (name, url, auth, seal(context, secret),
             datetime.now(timezone.utc).isoformat())).lastrowid)


def update(context: CodeeMainContext, server: CustomMcpServer, name: str,
           url: str, auth: str, secret: dict | None) -> bool:
    """``server`` is what the edit started from.

    A new ``secret`` is stored only if nobody changed the one of ``server``
    since then. ``secret`` None leaves the stored one: a run can renew it at
    this moment. That works only while the server still has this URL and auth,
    because a secret belongs to them. Returns False if nothing was stored, also
    if the server was deleted. Raises ValueError when another server has the name.
    """
    sealed = None if secret is None else seal(context, secret)
    with _unique(name), closing(get_db_connection(context)) as conn, conn:
        return bool(conn.execute(
            "UPDATE custom_mcp_server SET name = ?, url = ?, auth = ?,"
            " secret = COALESCE(?, secret) WHERE id = ? AND CASE"
            " WHEN ? IS NULL THEN url = ? AND auth = ? ELSE secret = ? END",
            (name, url, auth, sealed, server.id, sealed, url, auth,
             server.sealed)).rowcount)


@contextmanager
def _unique(name: str):
    try:
        yield
    except sqlite3.IntegrityError:
        raise ValueError(f"A server with the name {name} already exists.") from None


def replace_secret(context: CodeeMainContext, server: CustomMcpServer,
                   secret: dict, completed_sign_in: int | None = None
                   ) -> CustomMcpServer | None:
    """Store a new secret and return the server with it.

    ``completed_sign_in`` is the number of the sign-in that gave the secret.
    Without it, the stored number stays.

    None, and nothing is stored, if the secret is not the one of ``server`` any
    more. A new URL or auth always comes with a new secret, see ``update``.
    """
    if completed_sign_in is None:
        completed_sign_in = server.completed_sign_in
    sealed = seal(context, secret)
    with closing(get_db_connection(context)) as conn, conn:
        stored = conn.execute(
            "UPDATE custom_mcp_server SET secret = ?, completed_sign_in = ?"
            " WHERE id = ? AND secret = ?",
            (sealed, completed_sign_in, server.id, server.sealed)).rowcount
    return replace(server, sealed=sealed, secret=secret,
                   completed_sign_in=completed_sign_in) if stored else None


def next_sign_in(context: CodeeMainContext, server_id: int) -> int | None:
    """The number of a new sign-in: 1, 2, 3 for each server. A clock can give
    two sign-ins the same time, or go back. None if the server was deleted."""
    with closing(get_db_connection(context)) as conn, conn:
        row = conn.execute(
            "UPDATE custom_mcp_server SET sign_ins = sign_ins + 1 WHERE id = ?"
            " RETURNING sign_ins", (server_id,)).fetchone()
    return row[0] if row else None


def set_enabled(context: CodeeMainContext, server_id: int, enabled: bool) -> None:
    with closing(get_db_connection(context)) as conn, conn:
        conn.execute("UPDATE custom_mcp_server SET enabled = ? WHERE id = ?",
                     (enabled, server_id))


def delete(context: CodeeMainContext, server_id: int) -> None:
    with closing(get_db_connection(context)) as conn, conn:
        conn.execute("DELETE FROM custom_mcp_server WHERE id = ?", (server_id,))
