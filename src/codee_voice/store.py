"""``browser.db``: which Codee user each browser (link) belongs to, and the
browser commands of the agents (``skills/codee-browser/browser.py`` writes
them with plain SQL, so keep the two in step)."""
import json
import secrets
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

KEEP = timedelta(days=1)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        conn.execute("""CREATE TABLE IF NOT EXISTS commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            link TEXT NOT NULL,
            name TEXT NOT NULL,
            args TEXT NOT NULL,
            status TEXT NOT NULL,
            result TEXT,
            error TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL
        )""")
        return conn

    @property
    def shots_dir(self) -> Path:
        return self.path.parent / "shots"

    @property
    def recordings_dir(self) -> Path:
        return self.path.parent / "recordings"

    def new_recording(self) -> Path:
        folder = self.recordings_dir / (
            datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-")
            + secrets.token_hex(3))
        folder.mkdir(parents=True)
        return folder

    def claim_link(self, link: str, user: str) -> bool:
        """Mark the link seen; the first user keeps it. False for another user."""
        seen = now()
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO links (id, owner, last_seen)"
                         " VALUES (?, ?, ?)", (link, user, seen))
            return bool(conn.execute(
                "UPDATE links SET last_seen = ? WHERE id = ? AND owner = ?",
                (seen, link, user)).rowcount)

    def owner(self, link: str) -> str | None:
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT owner FROM links WHERE id = ?",
                               (link,)).fetchone()
        return row[0] if row else None

    def claim_command(self, link: str) -> dict | None:
        """The oldest queued command of the link, now marked sent."""
        with closing(self.connect()) as conn, conn:
            row = conn.execute(
                "UPDATE commands SET status = 'sent' WHERE id = (SELECT id"
                " FROM commands WHERE link = ? AND status = 'queued'"
                " ORDER BY id LIMIT 1) RETURNING id, name, args",
                (link,)).fetchone()
        if row is None:
            return None
        return {"id": row[0], "name": row[1], "args": json.loads(row[2])}

    def command_owner(self, command_id: int) -> str | None:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT links.owner FROM commands JOIN links"
                " ON links.id = commands.link WHERE commands.id = ?",
                (command_id,)).fetchone()
        return row[0] if row else None

    def finish(self, command_id: int, result, error: str) -> bool:
        """Store the answer of the panel. False when the CLI stopped waiting."""
        with closing(self.connect()) as conn, conn:
            return bool(conn.execute(
                "UPDATE commands SET status = ?, result = ?, error = ?"
                " WHERE id = ? AND status IN ('queued', 'sent')",
                ("failed" if error else "done", json.dumps(result), error,
                 command_id)).rowcount)

    def save_shot(self, command_id: int, png: bytes) -> Path:
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        path = self.shots_dir / f"{command_id}.png"
        path.write_bytes(png)
        return path

    def cleanup(self) -> None:
        """Remove commands, screenshots and recordings older than 1 day."""
        with closing(self.connect()) as conn, conn:
            conn.execute("DELETE FROM commands WHERE created < ?",
                         ((datetime.now(timezone.utc) - KEEP).isoformat(),))
        oldest = time.time() - KEEP.total_seconds()
        for shot in self.shots_dir.glob("*.png"):
            if shot.stat().st_mtime < oldest:
                shot.unlink(missing_ok=True)
        for folder in self.recordings_dir.glob("*/"):
            if folder.stat().st_mtime < oldest:
                shutil.rmtree(folder, ignore_errors=True)
