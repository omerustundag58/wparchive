"""Read-only archive queries shared by the CLI and the MCP server.

Nothing in this module writes to the database or media directory; it only
wraps Store queries and turns sqlite rows into JSON-friendly dictionaries.
"""

from __future__ import annotations

import threading
from pathlib import Path

from .config import Config
from .semantic import EmbeddingEngine, SemanticUnavailable, index_status, semantic_rank
from .store import Store, disk_usage_pct

MAX_PAGE_SIZE = 200
MAX_CONTEXT_WINDOW = 50


def _date_range(date_from: str | None, date_to: str | None) -> tuple[str | None, str | None]:
    if date_from and len(date_from) == 10:
        date_from = f"{date_from}T00:00:00+00:00"
    if date_to and len(date_to) == 10:
        date_to = f"{date_to}T23:59:59+00:00"
    return date_from, date_to


def _row(row) -> dict:
    data = dict(row)
    data.pop("raw_json", None)
    data.pop("media_path", None)
    return data


class ArchiveService:
    def __init__(self, store: Store, cfg: Config, engine=None):
        self.store = store
        self.cfg = cfg
        self._engine = engine
        self._engine_lock = threading.Lock()

    def _get_engine(self):
        with self._engine_lock:
            if self._engine is None:
                self._engine = EmbeddingEngine(self.cfg.semantic)
            return self._engine

    def close(self) -> None:
        with self._engine_lock:
            if self._engine is not None:
                try:
                    self._engine.close()
                except Exception:  # noqa: BLE001
                    pass
                self._engine = None

    def search(
        self,
        q: str | None = None,
        chat: str | int | None = None,
        sender: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        deleted: bool | None = None,
        kind: str | None = None,
        msg_kind: str | None = None,
        has_media: bool | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        date_from, date_to = _date_range(date_from, date_to)
        rows = self.store.search(
            q=q or None, chat=chat, sender=sender or None,
            date_from=date_from, date_to=date_to, deleted=deleted,
            kind=kind or None, msg_kind=msg_kind or None, has_media=has_media,
            page=page, page_size=page_size,
        )
        total = self.store.search_count(
            q=q or None, chat=chat, sender=sender or None,
            date_from=date_from, date_to=date_to, deleted=deleted,
            kind=kind or None, msg_kind=msg_kind or None, has_media=has_media,
        )
        return {
            "page": page,
            "page_size": page_size,
            "count": len(rows),
            "total": total,
            "results": [_row(r) for r in rows],
        }

    def semantic_search(
        self,
        q: str,
        chat: str | int | None = None,
        sender: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        deleted: bool | None = None,
        kind: str | None = None,
        msg_kind: str | None = None,
        has_media: bool | None = None,
        page: int = 1,
        page_size: int = 50,
        min_score: float | None = None,
    ) -> dict:
        """Semantic (embedding) search with the same filters as search().

        Read-only: reads the main DB + the separate semantic index and only
        sends the query text to the local embedding server. Requires an index
        built with ``wparchive semantic-index``.
        """
        if not str(q or "").strip():
            raise ValueError("semantic search query must not be empty")
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        date_from, date_to = _date_range(date_from, date_to)
        scored, info = semantic_rank(
            self.store, self.cfg, q, chat=chat, sender=sender or None,
            date_from=date_from, date_to=date_to, deleted=deleted,
            kind=kind or None, msg_kind=msg_kind or None, has_media=has_media,
            min_score=min_score, engine=self._get_engine(),
        )
        total = len(scored)
        offset = (page - 1) * page_size
        window = scored[offset:offset + page_size]
        results = []
        for row, score in window:
            item = _row(row)
            item["score"] = round(float(score), 4)
            results.append(item)
        return {
            "query": q.strip(),
            "mode": "semantic",
            "model": info["model"],
            "dimensions": info["dimensions"],
            "indexed_messages": info["indexed_messages"],
            "indexed_at": info.get("indexed_at"),
            "page": page,
            "page_size": page_size,
            "count": len(results),
            "total": total,
            "results": results,
        }

    def semantic_status(self) -> dict:
        return index_status(self.cfg)

    def recent(self, limit: int = 60, kind: str | None = None,
               msg_kind: str | None = None, has_media: bool | None = None) -> dict:
        limit = max(1, min(MAX_PAGE_SIZE, int(limit)))
        rows = self.store.recent(
            limit=limit, kind=kind or None, msg_kind=msg_kind or None,
            has_media=has_media,
        )
        return {"count": len(rows), "results": [_row(r) for r in rows]}

    def list_chats(self, kind: str | None = None) -> dict:
        rows = self.store.list_chats(kind=kind or None)
        return {"count": len(rows), "chats": [dict(r) for r in rows]}

    def get_chat_messages(self, chat_id: int, page: int = 1,
                          page_size: int = 50, msg_kind: str | None = None,
                          has_media: bool | None = None) -> dict:
        chat = self.store.get_chat(chat_id)
        if chat is None:
            raise LookupError(
                f"chat {chat_id} not found; use wparchive_list_chats to find valid chat ids"
            )
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        rows = self.store.chat_messages(
            chat_id, page=page, page_size=page_size,
            msg_kind=msg_kind or None, has_media=has_media,
        )
        return {
            "chat": dict(chat),
            "page": page,
            "page_size": page_size,
            "count": len(rows),
            "messages": [_row(r) for r in rows],
        }

    def get_message(self, chat_id: int, msg_id: str) -> dict:
        row = self.store.get_message_row(chat_id, msg_id)
        if row is None:
            raise LookupError(
                f"message {msg_id!r} not found in chat {chat_id}; "
                "use wparchive_search_messages or wparchive_get_chat_messages"
            )
        data = _row(row)
        sha = data.get("media_sha256")
        if sha:
            rec = self.store.get_media(sha)
            if rec is not None:
                media = dict(rec)
                resolved = self.cfg.storage.resolve_media_path(media["path"])
                media["path"] = str(resolved)
                media["exists"] = resolved.is_file()
                data["media"] = media
        return data

    def get_conversation_context(
        self, chat_id: int, msg_id: str, before: int = 10, after: int = 10,
    ) -> dict:
        """One message plus the messages immediately around it.

        The window is `before` messages preceding and `after` messages
        following the target, in strict chronological order (sent_at, then
        internal id as tie-breaker); ordering compares stored ISO-8601
        ``sent_at`` strings, which the normalizer writes in a single UTC
        ``+00:00`` format. before/after are clamped to 0..50 and the
        effective values are reported in the response. Read-only.
        """
        chat = self.store.get_chat(chat_id)
        if chat is None:
            raise LookupError(
                f"chat {chat_id} not found; use wparchive_list_chats to find valid chat ids"
            )
        target = self.store.get_message_row(chat_id, msg_id)
        if target is None:
            raise LookupError(
                f"message {msg_id!r} not found in chat {chat_id}; "
                "use wparchive_search_messages or wparchive_get_chat_messages"
            )
        before = max(0, min(MAX_CONTEXT_WINDOW, int(before)))
        after = max(0, min(MAX_CONTEXT_WINDOW, int(after)))
        before_rows, after_rows = self.store.context_messages(
            chat_id, target["sent_at"], target["id"], before, after,
        )

        def _ctx_row(row, is_target: bool) -> dict:
            data = _row(row)
            if "chat_jid" not in data:  # target row lacks the chats join
                data["chat_jid"] = chat["jid"]
                data["chat_name"] = chat["name"]
                data["chat_kind"] = chat["kind"]
            if "media_mime" not in data:  # target row lacks the media join
                data["media_mime"] = None
                if data.get("media_sha256"):
                    rec = self.store.get_media(data["media_sha256"])
                    if rec is not None:
                        data["media_mime"] = rec["mime"]
            data["is_target"] = is_target
            return data

        messages = (
            [_ctx_row(r, False) for r in before_rows]
            + [_ctx_row(target, True)]
            + [_ctx_row(r, False) for r in after_rows]
        )
        return {
            "chat": dict(chat),
            "chat_id": chat_id,
            "msg_id": msg_id,
            "before": before,
            "after": after,
            "count": len(messages),
            "messages": messages,
        }

    def get_media(self, sha256: str) -> dict:
        rec = self.store.get_media(sha256)
        if rec is None:
            raise LookupError(f"media {sha256!r} not found")
        data = dict(rec)
        resolved = self.cfg.storage.resolve_media_path(data["path"])
        data["path"] = str(resolved)
        data["exists"] = resolved.is_file()
        return data

    def list_senders(self, limit: int = 300) -> dict:
        limit = max(1, min(1000, int(limit)))
        rows = self.store.list_senders(limit=limit)
        return {"count": len(rows), "senders": [dict(r) for r in rows]}

    def stats(self) -> dict:
        first, last = self.store.message_date_range()
        media = self.store.media_stats()
        return {
            "messages": self.store.count_messages(),
            "chats": self.store.count_chats(),
            "deleted_messages": self.store.count_deleted(),
            "earliest_message": first,
            "latest_message": last,
            "media": media,
            "disk_used_percent": round(disk_usage_pct(self.cfg.storage.root), 2),
            "database_bytes": (
                self.cfg.storage.db_path.stat().st_size
                if self.cfg.storage.db_path.exists() else 0
            ),
            "semantic": index_status(self.cfg),
        }
