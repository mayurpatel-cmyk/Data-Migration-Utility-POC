import hashlib
import json
import os
import secrets
import sqlite3
import time
from typing import Any, Dict, Optional


STATE_TTL_SECONDS = 600
SUPPORTED_PROVIDERS = {"salesforce", "zoho", "zendesk", "hubspot"}
SUPPORTED_SIDES = {"source", "target"}


def _database_path() -> str:
    return os.environ.get("SURESHIFT_OAUTH_STATE_DB_PATH") or os.path.join(
        os.getcwd(), "SureShift_staging_databases", "oauth_state", "states.db"
    )


def _open_database(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if os.name != "nt" and not os.getenv("SURESHIFT_OAUTH_STATE_DB_PATH"):
        os.chmod(directory, 0o700)
    connection = sqlite3.connect(path, timeout=15)
    if os.name != "nt":
        os.chmod(path, 0o600)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS oauth_states (
            state_hash TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            user_id TEXT NOT NULL,
            side TEXT NOT NULL,
            context_json TEXT NOT NULL,
            expires_at REAL NOT NULL
        )
        """
    )
    return connection


def create_oauth_state(
    provider: str,
    user_id: str,
    side: str,
    context: Optional[Dict[str, Any]] = None,
) -> str:
    provider = provider.lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError("Unsupported OAuth provider.")
    if side not in SUPPORTED_SIDES:
        raise ValueError("OAuth side must be 'source' or 'target'.")
    if not user_id:
        raise ValueError("OAuth state requires an authenticated user.")

    state = secrets.token_urlsafe(32)
    now = time.time()
    connection = _open_database(_database_path())
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM oauth_states WHERE expires_at <= ?", (now,))
        connection.execute(
            """
            INSERT INTO oauth_states
                (state_hash, provider, user_id, side, context_json, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                hashlib.sha256(state.encode("utf-8")).hexdigest(),
                provider,
                str(user_id),
                side,
                json.dumps(context or {}),
                now + STATE_TTL_SECONDS,
            ),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return state


def consume_oauth_state(state: str, provider: str) -> Optional[Dict[str, Any]]:
    if (
        len(state) != 43
        or not state.isascii()
        or any(not (character.isalnum() or character in "_-") for character in state)
        or provider.lower() not in SUPPORTED_PROVIDERS
    ):
        return None

    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    connection = _open_database(_database_path())
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT provider, user_id, side, context_json, expires_at
            FROM oauth_states
            WHERE state_hash = ?
            """,
            (state_hash,),
        ).fetchone()
        connection.execute("DELETE FROM oauth_states WHERE state_hash = ?", (state_hash,))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    if not row or row[0] != provider.lower() or row[4] <= time.time():
        return None

    return {
        **json.loads(row[3]),
        "provider": row[0],
        "user_id": row[1],
        "side": row[2],
    }
