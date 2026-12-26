from sqlite3 import Connection
import sqlite3

from anyio import Path
from codee_main_context.context import CodeeMainContext


def _get_db_path(main_context: CodeeMainContext) -> Path:
    return main_context.data_dir / "codee.db"


def get_db_connection(main_context: CodeeMainContext) -> Connection:
    # Many agents and the dashboard write at the same time. The default 5 s
    # wait made writes fail with "database is locked" (lost runs, ghost jobs).
    # WAL lets readers work while one writer writes; the setting stays in the file.
    conn = sqlite3.connect(_get_db_path(main_context), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn
