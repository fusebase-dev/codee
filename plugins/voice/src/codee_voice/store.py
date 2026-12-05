"""``browser.db``: which Codee user each browser (link) belongs to."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("""CREATE TABLE IF NOT EXISTS links (
            id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            last_seen TEXT NOT NULL
        )""")
        return conn

    def claim_link(self, link: str, user: str) -> bool:
        """Mark the link seen; the first user keeps it. False for another user."""
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO links (id, owner, last_seen)"
                         " VALUES (?, ?, ?)", (link, user, now))
            return bool(conn.execute(
                "UPDATE links SET last_seen = ? WHERE id = ? AND owner = ?",
                (now, link, user)).rowcount)

    def owner(self, link: str) -> str | None:
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT owner FROM links WHERE id = ?",
                               (link,)).fetchone()
        return row[0] if row else None
