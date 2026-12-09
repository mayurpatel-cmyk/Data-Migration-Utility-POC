import os
import sqlite3
from typing import Optional


OWNER_META_KEY = "owner_user_id"


def set_validation_session_owner(connection: sqlite3.Connection, user_id: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO session_meta (key, value) VALUES (?, ?)",
        (OWNER_META_KEY, str(user_id)),
    )


def get_validation_session_owner(db_path: str) -> Optional[str]:
    if not os.path.isfile(db_path):
        return None

    connection = sqlite3.connect(db_path)
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_meta'"
        ).fetchone()
        if not table:
            return None
        row = connection.execute(
            "SELECT value FROM session_meta WHERE key = ?",
            (OWNER_META_KEY,),
        ).fetchone()
        return row[0] if row else None
    finally:
        connection.close()


def validation_session_is_owned(db_path: str, user_id: str) -> bool:
    owner = get_validation_session_owner(db_path)
    return owner is not None and owner == str(user_id)
