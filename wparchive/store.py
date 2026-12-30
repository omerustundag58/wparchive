"""SQLite storage: schema, transactions, search, backups.

Rules enforced here:
- One transaction per event (chat upsert + message + media + event row).
- Deleted messages keep their text/caption/media forever; only is_deleted,
  deleted_at, deleted_by, deletion_note are updated.
- Repeats (live message followed by history sync) are merged by
  UNIQUE(chat_id, msg_id) without duplicating rows or losing deletions.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from .normalize import NormalizedDeletion, NormalizedMessage, raw_json_of, utcnow_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
    id INTEGER PRIMARY KEY,
    jid TEXT UNIQUE NOT NULL,
    name TEXT,
    kind TEXT CHECK(kind IN ('group','dm','status','channel','other')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts(
    jid TEXT PRIMARY KEY,
    phone TEXT,
    saved_name TEXT,
    push_name TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media(
    sha256 TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    mime TEXT,
    orig_size INTEGER,
    stored_size INTEGER,
    width INTEGER,
    height INTEGER,
    duration REAL,
    compressed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chats(id),
    msg_id TEXT NOT NULL,
    sender_jid TEXT,
    sender_name TEXT,
    sent_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT,
    caption TEXT,
    media_sha256 TEXT REFERENCES media(sha256),
    quoted_msg_id TEXT,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    deleted_by TEXT,
    deletion_note TEXT,
    raw_json TEXT,
    UNIQUE(chat_id, msg_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, caption, content='messages', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text, caption)
    VALUES (new.id, new.text, new.caption);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, caption)
    VALUES ('delete', old.id, old.text, old.caption);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE OF text, caption ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, caption)
    VALUES ('delete', old.id, old.text, old.caption);
    INSERT INTO messages_fts(rowid, text, caption)
    VALUES (new.id, new.text, new.caption);
END;
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    chat_jid TEXT,
    msg_id TEXT,
    summary TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_time ON messages(chat_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_messages_time ON messages(sent_at);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_jid);
CREATE INDEX IF NOT EXISTS idx_messages_media ON messages(media_sha256);
-- serves "is_deleted = ?" filters with ORDER BY sent_at (no temp sort);
-- supersedes the old single-column idx_messages_deleted
CREATE INDEX IF NOT EXISTS idx_messages_deleted_time ON messages(is_deleted, sent_at);
"""

SHA_RE = re.compile(r"^[0-9a-f]{64}$")

# Message-kind filter aliases. "media" groups the visual media kinds; voice
# messages (audio) and documents stay separate because they are filterable on
# their own in every interface.
MESSAGE_KIND_FILTERS = (
    "media", "text", "audio", "document", "image", "video", "sticker",
    "reaction", "poll", "location", "contact", "other",
)
_MESSAGE_KIND_GROUPS = {"media": ("image", "video", "sticker")}

# The single kind stored on reaction rows; upper layers exclude them by
# default and pass include_reactions=True to see them.
REACTION_KIND = "reaction"


def _message_kind_condition(
    msg_kind: str | Sequence[str] | None,
) -> tuple[str | None, list]:
    """SQL condition for a message-kind filter (scalar or sequence).

    A sequence may mix aliases and concrete kinds ("media", "text", ...);
    aliases expand to their group members and duplicates are dropped.
    """
    if not msg_kind:
        return None, []
    if isinstance(msg_kind, str):
        values = _MESSAGE_KIND_GROUPS.get(msg_kind, (msg_kind,))
    else:
        expanded: list[str] = []
        for item in msg_kind:
            expanded.extend(_MESSAGE_KIND_GROUPS.get(item, (item,)))
        values = tuple(dict.fromkeys(expanded))
    if not values:
        return None, []
    if len(values) == 1:
        return "messages.kind = ?", [values[0]]
    placeholders = ",".join("?" for _ in values)
    return f"messages.kind IN ({placeholders})", list(values)


def _reaction_condition(include_reactions: bool | None) -> tuple[str | None, list]:
    """SQL condition excluding reaction rows unless they are wanted."""
    if include_reactions:
        return None, []
    return "messages.kind != ?", [REACTION_KIND]


def _has_media_condition(has_media: bool | None) -> str | None:
    if has_media is None:
        return None
    return "messages.media_sha256 IS NOT NULL" if has_media else "messages.media_sha256 IS NULL"


class _SearchClauses(NamedTuple):
    """Compiled WHERE/JOIN pieces shared by search() and search_count()."""
    conds: list[str]      # non-text filter conditions (LIKE fallback reuses these)
    clause: str           # full WHERE body ("fts MATCH ?" + filters, or "1=1")
    params: list          # parameter values in order: [fts_param?, *filter params]
    fts_join: str         # " JOIN messages_fts ..." when a MATCH is active, else ""
    filter_params: list   # parameter values for conds only (no FTS parameter)


def _like_pattern(value: str) -> str:
    """Escape LIKE wildcards so fallback search matches the literal query."""
    return "%" + (
        value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    ) + "%"


class Store:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, check_same_thread=False, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self.init_schema()

    # ---------------------------------------------------------------- schema
    def init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)
            self._migrate_chat_kinds()
            # Drop the redundant single-column index on existing databases;
            # idx_messages_deleted_time covers the same queries.
            self._conn.execute("DROP INDEX IF EXISTS idx_messages_deleted")

    def _migrate_chat_kinds(self) -> None:
        """Rebuild chats.kind CHECK to include 'channel' (SQLite needs a table rebuild)."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='chats'"
        ).fetchone()
        schema_sql = (row["sql"] if row else "") or ""
        if "'channel'" in schema_sql:
            return
        self._conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self._conn.execute("""CREATE TABLE chats__mig(
                id INTEGER PRIMARY KEY,
                jid TEXT UNIQUE NOT NULL,
                name TEXT,
                kind TEXT CHECK(kind IN ('group','dm','status','channel','other')),
                created_at TEXT NOT NULL
            )""")
            self._conn.execute("""INSERT INTO chats__mig(id, jid, name, kind, created_at)
                SELECT id, jid, name,
                       CASE WHEN kind = 'other' AND (jid LIKE '%@newsletter' OR jid LIKE '%@broadcast')
                            THEN 'channel' ELSE kind END,
                       created_at FROM chats""")
            self._conn.execute("DROP TABLE chats")
            self._conn.execute("ALTER TABLE chats__mig RENAME TO chats")
        finally:
            self._conn.execute("PRAGMA foreign_keys=ON")

    @contextmanager
    def _tx(self):
        """Single explicit transaction (BEGIN IMMEDIATE ... COMMIT)."""
        with self._lock:
            if self._conn.in_transaction:
                # nested use joins the outer transaction
                yield self._conn
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()

    # ------------------------------------------------------------------ chats
    def ensure_chat(self, jid: str, name: str | None = None, kind: str | None = None) -> int:
        """Return chat id, creating/updating the chat row if needed."""
        with self._tx() as conn:
            return self._ensure_chat(conn, jid, name, kind)

    @staticmethod
    def _ensure_chat(
        conn: sqlite3.Connection, jid: str, name: str | None = None, kind: str | None = None
    ) -> int:
        conn.execute(
            """INSERT INTO chats(jid, name, kind, created_at) VALUES(?,?,?,?)
               ON CONFLICT(jid) DO UPDATE SET
                 name = COALESCE(excluded.name, chats.name),
                 kind = COALESCE(chats.kind, excluded.kind)""",
            (jid, name, kind, utcnow_iso()),
        )
        row = conn.execute("SELECT id, kind FROM chats WHERE jid = ?", (jid,)).fetchone()
        if row["kind"] is None and kind:
            conn.execute("UPDATE chats SET kind = ? WHERE id = ?", (kind, row["id"]))
            return row["id"]
        return int(row["id"])

    def upsert_contact(
        self,
        jid: str,
        phone: str | None = None,
        saved_name: str | None = None,
        push_name: str | None = None,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO contacts(jid, phone, saved_name, push_name, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(jid) DO UPDATE SET
                     phone = COALESCE(excluded.phone, contacts.phone),
                     saved_name = COALESCE(excluded.saved_name, contacts.saved_name),
                     push_name = COALESCE(excluded.push_name, contacts.push_name),
                     updated_at = excluded.updated_at""",
                (jid, phone, saved_name, push_name, utcnow_iso()),
            )

    # --------------------------------------------------------------- messages
    def store_message(self, msg: NormalizedMessage, media_sha256: str | None = None) -> int:
        """Insert/merge a message atomically. Returns the row id.

        - existing rows are merged (COALESCE), never duplicated;
        - deletion columns are never touched;
        - a previously unknown revoked message gets its original content
          filled when the history sync delivers it later.
        """
        with self._tx() as conn:
            return self._store_message_tx(conn, msg, media_sha256)

    def store_messages(self, messages: list[NormalizedMessage]) -> list[int]:
        """Insert/merge a batch in one transaction. Returns row ids in order.

        Chat ids are cached within the batch. If the batch fails for any
        reason, the transaction is rolled back and each message is retried
        individually; failed rows get id 0 so the remaining messages still
        land.
        """
        if not messages:
            return []
        try:
            with self._tx() as conn:
                cache: dict[str, int] = {}
                return [self._store_message_tx(conn, m, chat_cache=cache) for m in messages]
        except Exception:  # noqa: BLE001 - fall back to per-row isolation
            ids: list[int] = []
            for m in messages:
                try:
                    ids.append(self.store_message(m))
                except Exception:  # noqa: BLE001 - one bad row must not drop the rest
                    ids.append(0)
            return ids

    def _store_message_tx(
        self,
        conn: sqlite3.Connection,
        msg: NormalizedMessage,
        media_sha256: str | None = None,
        chat_cache: dict[str, int] | None = None,
    ) -> int:
        chat_id = chat_cache.get(msg.chat_jid) if chat_cache is not None else None
        if chat_id is None:
            chat_id = self._ensure_chat(conn, msg.chat_jid, msg.chat_name, msg.chat_kind)
            if chat_cache is not None:
                chat_cache[msg.chat_jid] = chat_id
        elif msg.chat_name or msg.chat_kind:
            # Cached chat id: still apply a later message's name/kind when
            # the first item in the batch did not carry them.
            conn.execute(
                """UPDATE chats SET name = COALESCE(?, name),
                                    kind = COALESCE(kind, ?)
                   WHERE id = ?""",
                (msg.chat_name, msg.chat_kind, chat_id),
            )
        if msg.sender_jid and msg.sender_name:
            self._upsert_contact_tx(
                conn, msg.sender_jid, push_name=msg.sender_name
            )
        raw = raw_json_of(msg.raw)
        cur = conn.execute(
            """INSERT INTO messages(
                   chat_id, msg_id, sender_jid, sender_name, sent_at, received_at,
                   kind, text, caption, media_sha256, quoted_msg_id, raw_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                 sender_jid = COALESCE(messages.sender_jid, excluded.sender_jid),
                 sender_name = COALESCE(messages.sender_name, excluded.sender_name),
                 sent_at = COALESCE(messages.sent_at, excluded.sent_at),
                 received_at = COALESCE(excluded.received_at, messages.received_at),
                 kind = CASE
                     WHEN messages.kind = 'other' THEN excluded.kind
                     ELSE messages.kind END,
                 text = COALESCE(messages.text, excluded.text),
                 caption = COALESCE(messages.caption, excluded.caption),
                 media_sha256 = COALESCE(messages.media_sha256, excluded.media_sha256),
                 quoted_msg_id = COALESCE(messages.quoted_msg_id, excluded.quoted_msg_id),
                 raw_json = COALESCE(messages.raw_json, excluded.raw_json),
                 deletion_note = CASE
                     WHEN messages.deletion_note = 'original_missing'
                          AND (excluded.text IS NOT NULL
                               OR excluded.caption IS NOT NULL
                               OR excluded.media_sha256 IS NOT NULL)
                     THEN 'original_recovered_later'
                     ELSE messages.deletion_note END
               """,
            (
                chat_id,
                msg.msg_id,
                msg.sender_jid,
                msg.sender_name,
                msg.sent_at,
                msg.received_at,
                msg.kind,
                msg.text,
                msg.caption,
                media_sha256,
                msg.quoted_msg_id,
                raw,
            ),
        )
        row = conn.execute(
            "SELECT id FROM messages WHERE chat_id = ? AND msg_id = ?", (chat_id, msg.msg_id)
        ).fetchone()
        return int(row["id"])

    def _upsert_contact_tx(
        self,
        conn: sqlite3.Connection,
        jid: str,
        phone: str | None = None,
        saved_name: str | None = None,
        push_name: str | None = None,
    ) -> None:
        conn.execute(
            """INSERT INTO contacts(jid, phone, saved_name, push_name, updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(jid) DO UPDATE SET
                 phone = COALESCE(excluded.phone, contacts.phone),
                 saved_name = COALESCE(excluded.saved_name, contacts.saved_name),
                 push_name = COALESCE(excluded.push_name, contacts.push_name),
                 updated_at = excluded.updated_at""",
            (jid, phone, saved_name, push_name, utcnow_iso()),
        )

    def set_media_sha256(self, chat_id: int, msg_id: str, sha256: str) -> None:
        """Attach the archived media to a stored message."""
        with self._tx() as conn:
            conn.execute(
                """UPDATE messages SET media_sha256 = ?
                   WHERE chat_id = ? AND msg_id = ?
                     AND media_sha256 IS NULL""",
                (sha256, chat_id, msg_id),
            )

    # ------------------------------------------------------------------ media
    def upsert_media(self, rec: dict) -> None:
        payload = {
            "sha256": rec["sha256"],
            "path": rec["path"],
            "mime": rec.get("mime"),
            "orig_size": rec.get("orig_size"),
            "stored_size": rec.get("stored_size"),
            "width": rec.get("width"),
            "height": rec.get("height"),
            "duration": rec.get("duration"),
            "compressed": int(rec.get("compressed", 0)),
        }
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO media(sha256, path, mime, orig_size, stored_size,
                                     width, height, duration, compressed)
                   VALUES(:sha256, :path, :mime, :orig_size, :stored_size,
                          :width, :height, :duration, :compressed)
                   ON CONFLICT(sha256) DO UPDATE SET
                     path = excluded.path,
                     mime = COALESCE(media.mime, excluded.mime),
                     orig_size = COALESCE(excluded.orig_size, media.orig_size),
                     stored_size = COALESCE(excluded.stored_size, media.stored_size),
                     width = COALESCE(excluded.width, media.width),
                     height = COALESCE(excluded.height, media.height),
                     duration = COALESCE(excluded.duration, media.duration),
                     compressed = excluded.compressed""",
                payload,
            )

    def get_media(self, sha256: str) -> sqlite3.Row | None:
        if not SHA_RE.match(sha256):
            return None
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM media WHERE sha256 = ?", (sha256,)
            ).fetchone()

    # ------------------------------------------------------------------ events
    def add_event(
        self,
        kind: str,
        chat_jid: str | None = None,
        msg_id: str | None = None,
        summary: str | None = None,
        detail: str | None = None,
    ) -> None:
        try:
            with self._tx() as conn:
                conn.execute(
                    """INSERT INTO events(ts, kind, chat_jid, msg_id, summary, detail)
                       VALUES(?,?,?,?,?,?)""",
                    (utcnow_iso(), kind, chat_jid, msg_id, summary, detail),
                )
        except sqlite3.Error:
            pass  # event logging must never break archiving

    # ------------------------------------------------------------------ revoke
    def mark_deleted(self, chat_id: int, msg_id: str, deleted_at: str, deleted_by: str | None) -> bool:
        """Flag an existing message as deleted. Returns True if it existed."""
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE messages
                   SET is_deleted = 1,
                       deleted_at = COALESCE(deleted_at, ?),
                       deleted_by = COALESCE(deleted_by, ?),
                       deletion_note = COALESCE(deletion_note, 'revoked')
                   WHERE chat_id = ? AND msg_id = ?
                     AND is_deleted = 0""",
                (deleted_at, deleted_by, chat_id, msg_id),
            )
            return cur.rowcount > 0

    def record_missing_deletion(
        self, chat_id: int, msg_id: str, deleted_at: str, deleted_by: str | None
    ) -> None:
        """Keep a tombstone for a revoked message whose original we never saw."""
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO messages(
                       chat_id, msg_id, sent_at, received_at, kind,
                       is_deleted, deleted_at, deleted_by, deletion_note)
                   VALUES(?,?,?,?, 'other', 1, ?, ?, 'original_missing')
                   ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                     is_deleted = 1,
                     deleted_at = COALESCE(messages.deleted_at, excluded.deleted_at),
                     deleted_by = COALESCE(messages.deleted_by, excluded.deleted_by),
                     deletion_note = COALESCE(messages.deletion_note, 'original_missing')""",
                (chat_id, msg_id, deleted_at, utcnow_iso(), deleted_at, deleted_by),
            )

    def apply_deletion(self, deletion: NormalizedDeletion) -> str:
        """Process one revocation in a single transaction.

        Returns 'deleted' when the original message existed (its text/caption/
        media are untouched) and 'tombstone' when it was never archived.
        """
        with self._tx() as conn:
            chat_id = self._ensure_chat(conn, deletion.chat_jid)
            cur = conn.execute(
                """UPDATE messages
                   SET is_deleted = 1,
                       deleted_at = COALESCE(deleted_at, ?),
                       deleted_by = COALESCE(deleted_by, ?),
                       deletion_note = COALESCE(deletion_note, 'revoked')
                   WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0""",
                (deletion.deleted_at, deletion.deleted_by, chat_id, deletion.msg_id),
            )
            if cur.rowcount > 0:
                return "deleted"
            conn.execute(
                """INSERT INTO messages(
                       chat_id, msg_id, sent_at, received_at, kind,
                       is_deleted, deleted_at, deleted_by, deletion_note)
                   VALUES(?,?,?,?, 'other', 1, ?, ?, 'original_missing')
                   ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                     is_deleted = 1,
                     deleted_at = COALESCE(messages.deleted_at, excluded.deleted_at),
                     deleted_by = COALESCE(messages.deleted_by, excluded.deleted_by),
                     deletion_note = COALESCE(messages.deletion_note, 'original_missing')""",
                (chat_id, deletion.msg_id, deletion.deleted_at, utcnow_iso(),
                 deletion.deleted_at, deletion.deleted_by),
            )
            return "tombstone"

    def get_message_row(self, chat_id: int, msg_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
                (chat_id, msg_id),
            ).fetchone()

    # ------------------------------------------------------------------ search
    @staticmethod
    def _compile_search_clauses(
        q: str | None,
        chat: str | int | None,
        sender: str | None,
        date_from: str | None,
        date_to: str | None,
        deleted: bool | None,
        kind: str | None,
        msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        include_reactions: bool = True,
    ) -> _SearchClauses:
        """Single source of truth for the WHERE/JOIN SQL of search() and
        search_count(), so the two can never drift apart.

        Returns the FROM pieces, the non-text conditions (used verbatim by the
        LIKE fallback path), the full WHERE body and its parameters in the
        exact order the queries expect (FTS MATCH parameter first).
        """
        conds: list[str] = []      # non-text filters
        cparams: list = []
        fts_cond: str | None = None
        fts_param: str | None = None
        if q:
            terms = " ".join(f'"{w}"' for w in q.split() if w)
            if terms:
                fts_cond, fts_param = "messages_fts MATCH ?", terms
            else:
                conds.append("messages.text LIKE ? ESCAPE '\\'")
                cparams.append(_like_pattern(q))
        if chat is not None:
            if isinstance(chat, int) or str(chat).isdigit():
                conds.append("messages.chat_id = ?")
                cparams.append(int(chat))
            else:
                conds.append("chats.jid = ?")
                cparams.append(str(chat))
        if sender:
            conds.append("(messages.sender_jid = ? OR messages.sender_name LIKE ?)")
            cparams.extend([sender, f"%{sender}%"])
        if date_from:
            conds.append("messages.sent_at >= ?")
            cparams.append(date_from)
        if date_to:
            conds.append("messages.sent_at <= ?")
            cparams.append(date_to)
        if deleted is not None:
            conds.append("messages.is_deleted = ?")
            cparams.append(1 if deleted else 0)
        if kind:
            conds.append("chats.kind = ?")
            cparams.append(kind)
        mk_cond, mk_params = _message_kind_condition(msg_kind)
        if mk_cond:
            conds.append(mk_cond)
            cparams.extend(mk_params)
        hm_cond = _has_media_condition(has_media)
        if hm_cond:
            conds.append(hm_cond)
        rx_cond, rx_params = _reaction_condition(include_reactions)
        if rx_cond:
            conds.append(rx_cond)
            cparams.extend(rx_params)
        clause = " AND ".join(([fts_cond] if fts_cond else []) + conds) or "1=1"
        params = [*([fts_param] if fts_cond else []), *cparams]
        return _SearchClauses(
            conds=conds,
            clause=clause,
            params=params,
            fts_join=(
                " JOIN messages_fts ON messages_fts.rowid = messages.id"
                if fts_cond else ""
            ),
            filter_params=cparams,
        )

    def search(
        self,
        q: str | None = None,
        chat: str | int | None = None,
        sender: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        deleted: bool | None = None,
        kind: str | None = None,
        msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        page: int = 1,
        page_size: int = 50,
        include_reactions: bool = True,
    ) -> list[sqlite3.Row]:
        sc = self._compile_search_clauses(
            q, chat, sender, date_from, date_to, deleted, kind, msg_kind,
            has_media, include_reactions,
        )
        join = (
            "FROM messages JOIN chats ON chats.id = messages.chat_id "
            "LEFT JOIN media ON media.sha256 = messages.media_sha256"
        ) + sc.fts_join
        order = "ORDER BY bm25(messages_fts)" if sc.fts_join else "ORDER BY messages.sent_at DESC"
        offset = (max(1, page) - 1) * page_size
        select = (
            "SELECT messages.*, chats.jid AS chat_jid, chats.name AS chat_name, "
            "chats.kind AS chat_kind, media.path AS media_path, media.mime AS media_mime"
        )
        sql = f"{select} {join} WHERE {sc.clause} {order} LIMIT ? OFFSET ?"
        try:
            with self._lock:
                return self._conn.execute(
                    sql, [*sc.params, page_size, offset]
                ).fetchall()
        except sqlite3.OperationalError:
            # FTS syntax problem -> fall back to LIKE substring search
            like = _like_pattern(q) if q else None
            fallback_where = " AND ".join(
                ["messages.text LIKE ? ESCAPE '\\'"]
                + (sc.conds if sc.conds else ["1=1"])
            )
            sql = (
                f"{select} "
                f"FROM messages JOIN chats ON chats.id = messages.chat_id "
                f"LEFT JOIN media ON media.sha256 = messages.media_sha256 "
                f"WHERE {fallback_where} "
                f"ORDER BY messages.sent_at DESC LIMIT ? OFFSET ?"
            )
            with self._lock:
                return self._conn.execute(
                    sql, [like, *sc.filter_params, page_size, offset]
                ).fetchall()

    def count_messages(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"])

    def count_chats(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) AS c FROM chats").fetchone()["c"])

    def count_deleted(self) -> int:
        with self._lock:
            return int(self._conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE is_deleted = 1"
            ).fetchone()["c"])

    def earliest_message_sent_at(self) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT MIN(sent_at) AS t FROM messages").fetchone()
            return row["t"] if row and row["t"] else None

    def message_date_range(self) -> tuple[str | None, str | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(sent_at) AS first, MAX(sent_at) AS last FROM messages"
            ).fetchone()
            return ((row["first"] or None), (row["last"] or None)) if row else (None, None)

    def media_stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                """SELECT COUNT(*) AS count,
                          COALESCE(SUM(orig_size), 0) AS orig_bytes,
                          COALESCE(SUM(stored_size), 0) AS stored_bytes
                   FROM media"""
            ).fetchone()
            return {
                "count": int(row["count"]),
                "orig_bytes": int(row["orig_bytes"]),
                "stored_bytes": int(row["stored_bytes"]),
            }

    def search_count(
        self,
        q: str | None = None,
        chat: str | int | None = None,
        sender: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        deleted: bool | None = None,
        kind: str | None = None,
        msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        include_reactions: bool = True,
    ) -> int:
        """Mirror search() filters; return total rows matching them.

        Built from the same _compile_search_clauses() as search(), so the
        WHERE clause and parameter order are identical by construction.
        (No LEFT JOIN media here: it cannot change COUNT(*) and the count
        stays cheaper without it.)
        """
        sc = self._compile_search_clauses(
            q, chat, sender, date_from, date_to, deleted, kind, msg_kind,
            has_media, include_reactions,
        )
        sql = f"SELECT COUNT(*) FROM messages JOIN chats ON chats.id = messages.chat_id{sc.fts_join} WHERE {sc.clause}"
        try:
            with self._lock:
                raw = self._conn.execute(sql, sc.params).fetchone()
                return int(raw[0])
        except sqlite3.OperationalError:
            like = _like_pattern(q) if q else None
            fallback_where = " AND ".join(
                ["messages.text LIKE ? ESCAPE '\\'"]
                + (sc.conds if sc.conds else ["1=1"])
            )
            with self._lock:
                raw = self._conn.execute(
                    f"SELECT COUNT(*) FROM messages JOIN chats ON chats.id = messages.chat_id WHERE {fallback_where}",
                    [like, *sc.filter_params],
                ).fetchone()
                return int(raw[0])

    def list_senders(self, limit: int = 300) -> list[sqlite3.Row]:
        """Distinct senders by jid (for the UI dropdown)."""
        with self._lock:
            return self._conn.execute(
                """SELECT sender_jid, MAX(sender_name) AS sender_name,
                          COUNT(*) AS n_messages
                   FROM messages
                   WHERE sender_jid IS NOT NULL AND sender_jid != ''
                   GROUP BY sender_jid
                   ORDER BY n_messages DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()

    def recent(
        self, limit: int = 60, kind: str | None = None,
        msg_kind: str | Sequence[str] | None = None, has_media: bool | None = None,
        include_reactions: bool = True,
    ) -> list[sqlite3.Row]:
        conds: list[str] = []
        params: list = []
        if kind:
            conds.append("chats.kind = ?")
            params.append(kind)
        mk_cond, mk_params = _message_kind_condition(msg_kind)
        if mk_cond:
            conds.append(mk_cond)
            params.extend(mk_params)
        hm_cond = _has_media_condition(has_media)
        if hm_cond:
            conds.append(hm_cond)
        rx_cond, rx_params = _reaction_condition(include_reactions)
        if rx_cond:
            conds.append(rx_cond)
            params.extend(rx_params)
        where = " WHERE " + " AND ".join(conds) if conds else ""
        params.append(limit)
        with self._lock:
            return self._conn.execute(
                """SELECT messages.*, chats.jid AS chat_jid, chats.name AS chat_name,
                          chats.kind AS chat_kind,
                          media.path AS media_path, media.mime AS media_mime
                   FROM messages JOIN chats ON chats.id = messages.chat_id
                   LEFT JOIN media ON media.sha256 = messages.media_sha256
                   """
                + where
                + " ORDER BY messages.sent_at DESC, messages.id DESC LIMIT ?",
                params,
            ).fetchall()

    def get_chat(self, chat_id: int) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM chats WHERE id = ?", (chat_id,)
            ).fetchone()

    def list_chats(self, kind: str | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if kind:
                return self._conn.execute(
                    """SELECT chats.*,
                              (SELECT COUNT(*) FROM messages WHERE chat_id = chats.id) AS n_messages,
                              (SELECT MAX(sent_at) FROM messages WHERE chat_id = chats.id) AS last_at
                       FROM chats WHERE chats.kind = ? ORDER BY last_at DESC""",
                    (kind,),
                ).fetchall()
            return self._conn.execute(
                """SELECT chats.*,
                          (SELECT COUNT(*) FROM messages WHERE chat_id = chats.id) AS n_messages,
                          (SELECT MAX(sent_at) FROM messages WHERE chat_id = chats.id) AS last_at
                   FROM chats ORDER BY last_at DESC"""
            ).fetchall()

    def chat_messages(
        self, chat_id: int, page: int = 1, page_size: int = 50,
        msg_kind: str | Sequence[str] | None = None, has_media: bool | None = None,
        include_reactions: bool = True,
    ) -> list[sqlite3.Row]:
        """One page of a chat's history: page 1 = the NEWEST page_size
        messages, ascending inside the page; ?page=N walks back in time.

        Same rows as the old COUNT+ASC+OFFSET math, but implemented as a
        DESC scan over idx_messages_chat_time (offset (page-1)*page_size)
        reversed in Python: page 1 costs a seek + page_size rows instead of
        skipping ~all of a chat's index entries, and the per-page COUNT(*)
        query is gone.
        """
        page = max(1, page)
        conds = ["messages.chat_id = ?"]
        params: list = [chat_id]
        mk_cond, mk_params = _message_kind_condition(msg_kind)
        if mk_cond:
            conds.append(mk_cond)
            params.extend(mk_params)
        hm_cond = _has_media_condition(has_media)
        if hm_cond:
            conds.append(hm_cond)
        rx_cond, rx_params = _reaction_condition(include_reactions)
        if rx_cond:
            conds.append(rx_cond)
            params.extend(rx_params)
        params.extend([page_size, (page - 1) * page_size])
        with self._lock:
            rows = self._conn.execute(
                """SELECT messages.*, media.path AS media_path, media.mime AS media_mime,
                          media.compressed AS media_compressed
                   FROM messages LEFT JOIN media ON media.sha256 = messages.media_sha256
                   WHERE """ + " AND ".join(conds) + """
                   ORDER BY messages.sent_at DESC, messages.id DESC
                   LIMIT ? OFFSET ?""",
                params,
            ).fetchall()
            rows.reverse()  # page reads newest->oldest; display wants ascending
            return rows

    def context_messages(
        self, chat_id: int, sent_at: str, row_id: int, before: int, after: int,
        include_reactions: bool = True, exclude_kinds: Sequence[str] = (),
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        """Messages immediately around one message, ordered chronologically.

        Position is the (sent_at, id) tuple, so same-timestamp messages keep
        a stable order. Returns (before_rows, after_rows): up to *before*
        rows preceding the target and up to *after* rows following it, both
        ascending; the target row itself is never included.

        Kinds listed in ``exclude_kinds`` (plus reaction rows unless
        ``include_reactions``) are filtered out inside the SQL window queries,
        so before/after counts stay consistent with what is returned.
        """
        excluded: list[str] = [k for k in exclude_kinds if k]
        if not include_reactions and REACTION_KIND not in excluded:
            excluded.append(REACTION_KIND)
        select = (
            "SELECT messages.*, chats.jid AS chat_jid, chats.name AS chat_name, "
            "chats.kind AS chat_kind, media.path AS media_path, media.mime AS media_mime "
            "FROM messages JOIN chats ON chats.id = messages.chat_id "
            "LEFT JOIN media ON media.sha256 = messages.media_sha256"
        )
        if excluded:
            marks = ",".join("?" for _ in excluded)
            select += f" WHERE messages.chat_id = ? AND messages.kind NOT IN ({marks}) AND "
            base_params: list = [chat_id, *excluded]
        else:
            select += " WHERE messages.chat_id = ? AND "
            base_params = [chat_id]
        with self._lock:
            before_rows = self._conn.execute(
                f"{select} "
                "(messages.sent_at < ? OR (messages.sent_at = ? AND messages.id < ?)) "
                "ORDER BY messages.sent_at DESC, messages.id DESC LIMIT ?",
                [*base_params, sent_at, sent_at, row_id, before],
            ).fetchall()
            before_rows.reverse()  # nearest-to-target last -> ascending
            after_rows = self._conn.execute(
                f"{select} "
                "(messages.sent_at > ? OR (messages.sent_at = ? AND messages.id > ?)) "
                "ORDER BY messages.sent_at ASC, messages.id ASC LIMIT ?",
                [*base_params, sent_at, sent_at, row_id, after],
            ).fetchall()
            return before_rows, after_rows

    def messages_between(self, date_from: str, date_to: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                """SELECT messages.*, chats.jid AS chat_jid, chats.name AS chat_name,
                          chats.kind AS chat_kind,
                          media.path AS media_path, media.mime AS media_mime
                   FROM messages
                   JOIN chats ON chats.id = messages.chat_id
                   LEFT JOIN media ON media.sha256 = messages.media_sha256
                   WHERE messages.sent_at >= ? AND messages.sent_at <= ?
                   ORDER BY messages.chat_id, messages.sent_at, messages.id""",
                (date_from, date_to),
            ).fetchall()

    # ---------------------------------------------------------- semantic search
    def embedding_sources(self) -> list[sqlite3.Row]:
        """Message id + text/caption for embedding/index maintenance."""
        with self._lock:
            return self._conn.execute(
                "SELECT id, text, caption FROM messages ORDER BY id"
            ).fetchall()

    def semantic_candidates(
        self,
        chat: str | int | None = None,
        sender: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        deleted: bool | None = None,
        kind: str | None = None,
        msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        include_reactions: bool = True,
    ) -> list[sqlite3.Row]:
        """All messages matching the usual filters, without raw_json, for
        vector ranking. Filter semantics are identical to search()."""
        sc = self._compile_search_clauses(
            None, chat, sender, date_from, date_to, deleted, kind, msg_kind,
            has_media, include_reactions,
        )
        select = (
            "SELECT messages.id, messages.chat_id, messages.msg_id, "
            "messages.sender_jid, messages.sender_name, messages.sent_at, "
            "messages.received_at, messages.kind, messages.text, messages.caption, "
            "messages.media_sha256, messages.quoted_msg_id, messages.is_deleted, "
            "messages.deleted_at, messages.deleted_by, messages.deletion_note, "
            "chats.jid AS chat_jid, chats.name AS chat_name, chats.kind AS chat_kind, "
            "media.path AS media_path, media.mime AS media_mime "
            "FROM messages JOIN chats ON chats.id = messages.chat_id "
            "LEFT JOIN media ON media.sha256 = messages.media_sha256 "
            f"WHERE {sc.clause} ORDER BY messages.sent_at DESC, messages.id DESC"
        )
        with self._lock:
            return self._conn.execute(select, sc.params).fetchall()

    def messages_for_media_shas(self, shas: list[str]) -> list[sqlite3.Row]:
        """Messages attached to the given media sha256 values (newest first)."""
        values = [str(s) for s in shas if s]
        if not values:
            return []
        marks = ",".join("?" for _ in values)
        sql = (
            "SELECT messages.*, chats.jid AS chat_jid, chats.name AS chat_name, "
            "chats.kind AS chat_kind, media.path AS media_path, media.mime AS media_mime "
            "FROM messages JOIN chats ON chats.id = messages.chat_id "
            "LEFT JOIN media ON media.sha256 = messages.media_sha256 "
            f"WHERE messages.media_sha256 IN ({marks}) "
            "ORDER BY messages.sent_at DESC, messages.id DESC"
        )
        with self._lock:
            return self._conn.execute(sql, values).fetchall()

    def chats_for_media_shas(self, shas: list[str]) -> dict[str, list[sqlite3.Row]]:
        """Distinct chats whose messages reference each media sha256.

        Returns ``{sha256: [chat row (id, jid, name, kind), ...]}``; shas with
        no linked messages map to an empty list. Used to tell group vs DM
        media apart in the read-only media tools.
        """
        values = [str(s) for s in shas if s]
        if not values:
            return {}
        marks = ",".join("?" for _ in values)
        sql = (
            "SELECT DISTINCT messages.media_sha256 AS sha, chats.id, chats.jid, "
            "chats.name, chats.kind "
            "FROM messages JOIN chats ON chats.id = messages.chat_id "
            f"WHERE messages.media_sha256 IN ({marks}) "
            "ORDER BY chats.id"
        )
        links: dict[str, list[sqlite3.Row]] = {sha: [] for sha in values}
        with self._lock:
            for row in self._conn.execute(sql, values):
                links.setdefault(str(row["sha"]), []).append(row)
        return links

    def get_messages_by_ids(
        self, chat_id: int, msg_ids: Sequence[str],
    ) -> list[sqlite3.Row]:
        """Fetch several messages of one chat in the requested order.

        Only found msg_ids are returned (missing ones are the caller's job to
        report); duplicates in ``msg_ids`` yield the same row twice.
        """
        wanted = [str(m) for m in msg_ids if str(m)]
        if not wanted:
            return []
        marks = ",".join("?" for _ in set(wanted))
        sql = (
            "SELECT messages.*, media.path AS media_path, media.mime AS media_mime, "
            "media.compressed AS media_compressed "
            "FROM messages LEFT JOIN media ON media.sha256 = messages.media_sha256 "
            f"WHERE messages.chat_id = ? AND messages.msg_id IN ({marks})"
        )
        with self._lock:
            by_id = {
                row["msg_id"]: row
                for row in self._conn.execute(sql, [chat_id, *set(wanted)])
            }
        return [by_id[m] for m in wanted if m in by_id]

    def chats_by_ids(self, ids: Sequence[int]) -> dict[int, sqlite3.Row]:
        """Chat rows by numeric id (missing ids are absent from the result)."""
        values = sorted({int(i) for i in ids})
        if not values:
            return {}
        marks = ",".join("?" for _ in values)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM chats WHERE id IN ({marks})", values
            ).fetchall()
        return {int(r["id"]): r for r in rows}

    def get_chat_by_jid(self, jid: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM chats WHERE jid = ?", (str(jid),)
            ).fetchone()

    def last_senders_for_chats(self, chat_ids: Sequence[int]) -> dict[int, sqlite3.Row]:
        """Most recent message sender per chat id (for resolve_chat hints).

        Uses ROW_NUMBER() over the (sent_at DESC, id DESC) window, mirroring
        the chat_messages ordering; chats without messages are absent.
        """
        values = sorted({int(i) for i in chat_ids})
        if not values:
            return {}
        marks = ",".join("?" for _ in values)
        sql = (
            "SELECT chat_id, sender_name, sender_jid, sent_at FROM ("
            "SELECT messages.chat_id AS chat_id, messages.sender_name, "
            "messages.sender_jid, messages.sent_at, ROW_NUMBER() OVER ("
            "PARTITION BY messages.chat_id ORDER BY messages.sent_at DESC, "
            "messages.id DESC) AS rn FROM messages "
            f"WHERE messages.chat_id IN ({marks})"
            ") WHERE rn = 1"
        )
        with self._lock:
            rows = self._conn.execute(sql, values).fetchall()
        return {int(r["chat_id"]): r for r in rows}

    def media_caption_candidates(self, limit: int = 50000) -> list[sqlite3.Row]:
        """(media_sha256, caption, text) of media messages with a caption.

        Small read for search_media_text's caption matching: captions are
        short, so folding them in Python (Turkish-aware) stays cheap; the
        limit bounds pathological archives.
        """
        with self._lock:
            return self._conn.execute(
                """SELECT media_sha256, caption, text FROM messages
                   WHERE media_sha256 IS NOT NULL
                     AND caption IS NOT NULL AND caption != ''
                   ORDER BY sent_at DESC LIMIT ?""",
                (max(1, int(limit)),),
            ).fetchall()

    def _digest_clauses(
        self,
        chat_ids: list[int] | None,
        chat_jids: list[str] | None,
        date_from: str | None,
        date_to: str | None,
        kinds: Sequence[str] | None,
        include_reactions: bool,
        skip_empty: bool,
        cursor_sent_at: str | None,
        cursor_id: int | None,
    ) -> tuple[str, list]:
        """Shared WHERE body + params for digest_messages()/digest_count()."""
        conds: list[str] = []
        params: list = []
        if chat_ids:
            marks = ",".join("?" for _ in chat_ids)
            conds.append(f"messages.chat_id IN ({marks})")
            params.extend(chat_ids)
        if chat_jids:
            marks = ",".join("?" for _ in chat_jids)
            conds.append(f"chats.jid IN ({marks})")
            params.extend(chat_jids)
        if date_from:
            conds.append("messages.sent_at >= ?")
            params.append(date_from)
        if date_to:
            conds.append("messages.sent_at <= ?")
            params.append(date_to)
        mk_cond, mk_params = _message_kind_condition(kinds or None)
        if mk_cond:
            conds.append(mk_cond)
            params.extend(mk_params)
        rx_cond, rx_params = _reaction_condition(include_reactions)
        if rx_cond:
            conds.append(rx_cond)
            params.extend(rx_params)
        if skip_empty:
            # Noise markers: system rows that carry no content at all (they
            # are never deletions; deleted originals are always kept).
            conds.append(
                "(messages.is_deleted = 1 OR "
                "(messages.text IS NOT NULL AND messages.text != '') OR "
                "(messages.caption IS NOT NULL AND messages.caption != ''))"
            )
        if cursor_sent_at is not None and cursor_id is not None:
            conds.append(
                "(messages.sent_at > ? OR "
                "(messages.sent_at = ? AND messages.id > ?))"
            )
            params.extend([cursor_sent_at, cursor_sent_at, cursor_id])
        return (" AND ".join(conds) if conds else "1=1"), params

    def digest_messages(
        self,
        chat_ids: list[int] | None = None,
        chat_jids: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        kinds: Sequence[str] | None = None,
        include_reactions: bool = False,
        skip_empty: bool = True,
        cursor_sent_at: str | None = None,
        cursor_id: int | None = None,
        limit: int = 200,
    ) -> list[sqlite3.Row]:
        """Chronological page for digest(): oldest first, capped at ``limit``.

        Read-only summary query over the same rows the message tools return,
        with reactions and empty system rows filtered out by default.
        """
        clause, params = self._digest_clauses(
            chat_ids, chat_jids, date_from, date_to, kinds,
            include_reactions, skip_empty, cursor_sent_at, cursor_id,
        )
        sql = (
            "SELECT messages.*, chats.jid AS chat_jid, chats.name AS chat_name, "
            "chats.kind AS chat_kind, media.path AS media_path, media.mime AS media_mime "
            "FROM messages JOIN chats ON chats.id = messages.chat_id "
            "LEFT JOIN media ON media.sha256 = messages.media_sha256 "
            f"WHERE {clause} "
            "ORDER BY messages.sent_at ASC, messages.id ASC LIMIT ?"
        )
        with self._lock:
            return self._conn.execute(sql, [*params, max(1, int(limit))]).fetchall()

    def digest_count(
        self,
        chat_ids: list[int] | None = None,
        chat_jids: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        kinds: Sequence[str] | None = None,
        include_reactions: bool = False,
        skip_empty: bool = True,
        cursor_sent_at: str | None = None,
        cursor_id: int | None = None,
    ) -> int:
        """Total rows matching digest_messages() filters (no LIMIT applied)."""
        clause, params = self._digest_clauses(
            chat_ids, chat_jids, date_from, date_to, kinds,
            include_reactions, skip_empty, cursor_sent_at, cursor_id,
        )
        sql = (
            "SELECT COUNT(*) FROM messages JOIN chats ON chats.id = messages.chat_id "
            f"WHERE {clause}"
        )
        with self._lock:
            return int(self._conn.execute(sql, params).fetchone()[0])

    # ------------------------------------------------------------------ backup
    def optimize_db(self) -> None:
        """Explicit maintenance (only via `python -m wparchive db-optimize`;
        NEVER run automatically, so the storage layout is untouched day-to-day):
        merges the FTS5 b-trees ('optimize') and checkpoints the WAL.
        Safe to run while other services have the DB open.
        """
        with self._lock, self._conn:
            self._conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('optimize')")
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass

    def backup_to(self, dest: Path) -> None:
        """Consistent snapshot via the SQLite backup API (works with WAL)."""
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._lock:
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            if tmp.exists():
                tmp.unlink()
            dst = sqlite3.connect(tmp)
            try:
                self._conn.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
            tmp.replace(dest)
        self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def disk_usage_pct(path: str | Path) -> float:
    """Used-percentage of the filesystem holding *path*."""
    usage = shutil.disk_usage(path)
    total = usage.total or 1
    return usage.used * 100.0 / total
