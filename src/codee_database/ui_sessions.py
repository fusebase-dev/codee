"""Who is signed in to the admin UI, while a plugin signs users in.

The table has only a SHA-256 hash of each token, so a copy of the database does
not let anyone in. The functions raise ``sqlite3.Error``: "the database is busy"
must not look like "not signed in".
"""
import hashlib
import secrets
import time
from contextlib import closing
from sqlite3 import Connection

from codee_database.database import get_db_connection
from codee_main_context.context import CodeeMainContext

SESSION = "session"
# The one-time link of ``codee-agent sign-in-link``. It is not a session.
LINK = "link"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _connect(context: CodeeMainContext) -> Connection:
    conn = get_db_connection(context)
    conn.execute("""CREATE TABLE IF NOT EXISTS ui_sessions (
        hash TEXT PRIMARY KEY, kind TEXT NOT NULL, email TEXT NOT NULL,
        expires REAL NOT NULL)""")
    return conn


def create(context: CodeeMainContext, email: str, seconds: int,
           kind: str = SESSION) -> str:
    """Start a session, or make a link, and return its token."""
    token = secrets.token_urlsafe(32)
    now = time.time()
    with closing(_connect(context)) as conn, conn:
        conn.execute("DELETE FROM ui_sessions WHERE expires <= ?", (now,))
        conn.execute("INSERT INTO ui_sessions VALUES (?, ?, ?, ?)",
                     (_hash(token), kind, email, now + seconds))
    return token


def email(context: CodeeMainContext, token: str) -> str | None:
    """The user of a session that has not ended, or None."""
    if not token:
        return None
    with closing(_connect(context)) as conn:
        row = conn.execute(
            "SELECT email FROM ui_sessions"
            " WHERE hash = ? AND kind = ? AND expires > ?",
            (_hash(token), SESSION, time.time())).fetchone()
    return row[0] if row else None


def take_link(context: CodeeMainContext, token: str) -> str | None:
    """The user of a link that has not ended, or None. It works one time."""
    with closing(_connect(context)) as conn, conn:
        # One statement: two requests at the same time cannot both get the row.
        row = conn.execute(
            "DELETE FROM ui_sessions"
            " WHERE hash = ? AND kind = ? AND expires > ? RETURNING email",
            (_hash(token), LINK, time.time())).fetchone()
    return row[0] if row else None


def delete(context: CodeeMainContext, token: str) -> None:
    """End a session."""
    with closing(_connect(context)) as conn, conn:
        conn.execute("DELETE FROM ui_sessions WHERE hash = ? AND kind = ?",
                     (_hash(token), SESSION))


def delete_all(context: CodeeMainContext) -> None:
    """End the sessions of all people, and all links."""
    with closing(_connect(context)) as conn, conn:
        conn.execute("DELETE FROM ui_sessions")
