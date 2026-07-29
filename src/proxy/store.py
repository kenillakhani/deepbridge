"""
Durable storage for ConversationTracker state, so DeepSeek sessions survive a proxy
restart.

Without this, the tracker lives only in memory: restart the proxy and every returning
Claude Code session (same metadata session id) looks brand-new, so the proxy mints a
FRESH DeepSeek web chat and abandons the one it was chaining. Persisting the mapping
(conversation key -> ds_session_id + parent_message_id + sent turn signatures) lets a
post-restart request resume the exact same DeepSeek chat.

SQLite is used (single file, no server, atomic writes) rather than a hand-rolled JSON
file so a crash mid-write can't corrupt the whole store. One row per conversation key.

NOTE on parent_message_id: DeepSeek validates it as a u32 integer, so it is stored in an
INTEGER column and read back as an int — never stringified (a string parent id triggers a
422 on the next turn).
"""
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class ConversationRecord:
    """One persisted conversation -> DeepSeek session mapping."""
    key: str
    ds_session_id: Optional[str] = None
    parent_message_id: Optional[Any] = None      # native int (u32) or None
    sent_signatures: List[str] = field(default_factory=list)
    last_used: float = 0.0


class ConversationStore:
    """
    SQLite-backed persistence for conversation records.

    Thread-safe: a single connection is shared with `check_same_thread=False` and every
    access is guarded by an internal lock (the tracker also commits under its own lock, so
    contention is minimal). `load_all()` is called once on startup; `upsert()` on each
    committed turn.
    """

    def __init__(self, db_path: str):
        self._path = db_path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        # isolation_level=None -> autocommit; each statement is its own durable transaction.
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                key               TEXT PRIMARY KEY,
                ds_session_id     TEXT,
                parent_message_id INTEGER,
                sent_signatures   TEXT NOT NULL DEFAULT '[]',
                last_used         REAL NOT NULL DEFAULT 0
            )
            """
        )

    def load_all(self) -> Dict[str, ConversationRecord]:
        """Load every stored conversation into a {key: ConversationRecord} dict."""
        out: Dict[str, ConversationRecord] = {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, ds_session_id, parent_message_id, sent_signatures, last_used "
                "FROM conversations"
            ).fetchall()
        for key, ds_id, parent, sigs_json, last_used in rows:
            try:
                sigs = json.loads(sigs_json) if sigs_json else []
            except (json.JSONDecodeError, TypeError):
                sigs = []
            out[key] = ConversationRecord(
                key=key,
                ds_session_id=ds_id,
                parent_message_id=parent,   # INTEGER column -> Python int (or None)
                sent_signatures=sigs,
                last_used=last_used or 0.0,
            )
        logger.info("loaded %d persisted conversation(s) from %s", len(out), self._path)
        return out

    def upsert(self, rec: ConversationRecord) -> None:
        """Insert or replace one conversation record."""
        # Guard the u32 contract: persist the parent id as an int when it is one, else NULL.
        parent = rec.parent_message_id
        if isinstance(parent, bool):  # bool is an int subclass — never a valid id
            parent = None
        elif parent is not None and not isinstance(parent, int):
            try:
                parent = int(parent)
            except (TypeError, ValueError):
                parent = None
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversations (key, ds_session_id, parent_message_id, "
                "sent_signatures, last_used) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "ds_session_id=excluded.ds_session_id, "
                "parent_message_id=excluded.parent_message_id, "
                "sent_signatures=excluded.sent_signatures, "
                "last_used=excluded.last_used",
                (rec.key, rec.ds_session_id, parent,
                 json.dumps(rec.sent_signatures), rec.last_used),
            )

    def delete(self, keys: List[str]) -> None:
        """Remove records (used when the tracker evicts stale/LRU conversations)."""
        if not keys:
            return
        with self._lock:
            self._conn.executemany(
                "DELETE FROM conversations WHERE key = ?", [(k,) for k in keys]
            )

    def export_json(self, path: str) -> int:
        """
        Write every mapping to a human-readable JSON file; returns the record count.

        SQLite remains the source of truth (atomic writes survive a crash mid-turn), but a
        JSON snapshot is portable — copy the resume state to another machine, keep a backup
        before pruning, or inspect it without a sqlite client.
        """
        records = self.load_all()
        payload = {
            "version": 1,
            "exported_at": time.time(),
            "conversations": [
                {
                    "key": r.key,
                    "ds_session_id": r.ds_session_id,
                    "parent_message_id": r.parent_message_id,
                    "sent_signatures": r.sent_signatures,
                    "last_used": r.last_used,
                }
                for r in records.values()
            ],
        }
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)   # atomic: never leaves a half-written export in place
        logger.info("exported %d conversation(s) to %s", len(records), path)
        return len(records)

    def import_json(self, path: str) -> int:
        """Load mappings from a JSON export (upsert, so existing rows are updated)."""
        with open(path) as f:
            payload = json.load(f)
        rows = payload.get("conversations", []) if isinstance(payload, dict) else []
        n = 0
        for row in rows:
            if not isinstance(row, dict) or not row.get("key"):
                continue
            self.upsert(ConversationRecord(
                key=row["key"],
                ds_session_id=row.get("ds_session_id"),
                parent_message_id=row.get("parent_message_id"),
                sent_signatures=row.get("sent_signatures") or [],
                last_used=row.get("last_used") or 0.0,
            ))
            n += 1
        logger.info("imported %d conversation(s) from %s", n, path)
        return n

    def prune(self, older_than_seconds: float) -> int:
        """Delete mappings idle longer than `older_than_seconds`; returns rows removed."""
        cutoff = time.time() - older_than_seconds
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM conversations WHERE last_used < ?", (cutoff,))
            return cur.rowcount or 0

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
