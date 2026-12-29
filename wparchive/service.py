"""Read-only archive queries shared by the CLI and the MCP server.

Nothing in this module writes to the database or media directory; it only
wraps Store queries and turns sqlite rows into JSON-friendly dictionaries.

Timezone rules: the archive database always stores UTC ISO-8601 timestamps.
Date-only filter bounds (YYYY-MM-DD) mean the local calendar day in the
configured archive timezone (config `timezone`, default Europe/Istanbul);
every result row additionally carries ``*_local`` timestamp fields rendered
in that timezone, next to the original UTC fields.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config
from .extract import extraction_status as _extraction_status
from .extract import list_extractions
from .tasks import (
    due_tasks as _due_tasks,
    list_tasks as _list_tasks,
    task_stats as _task_stats,
    upcoming_tasks as _upcoming_tasks,
)
from .normalize import parse_iso
from .semantic import EmbeddingEngine, SemanticUnavailable, index_status, semantic_rank
from .store import Store, disk_usage_pct

MAX_PAGE_SIZE = 200
MAX_CONTEXT_WINDOW = 50
DEFAULT_TIMEZONE = "Europe/Istanbul"

log = logging.getLogger("wparchive.service")


def resolve_tz(name: str | None = None) -> tzinfo:
    """ZoneInfo for the configured timezone; unknown names fall back to UTC."""
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except Exception:  # noqa: BLE001 - unknown key / missing tz database entry
        log.warning("unknown timezone %r; falling back to UTC", name)
        return UTC


def local_day_bounds(date_str: str, tz=None) -> tuple[str, str]:
    """UTC ISO bounds (start, end) covering one local calendar day.

    Example: '2026-12-29' in Europe/Istanbul (UTC+3, no DST) becomes
    ('2026-12-28T21:00:00+00:00', '2026-12-29T20:59:59.999999+00:00').
    """
    zone = tz or resolve_tz(None)
    day = date.fromisoformat(str(date_str).strip())
    start = datetime(day.year, day.month, day.day, tzinfo=zone)
    end = datetime(day.year, day.month, day.day, 23, 59, 59, 999999, tzinfo=zone)
    return (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())


def normalize_date_bound(value: str | None, tz=None, end: bool = False) -> str | None:
    """Normalize one user date-filter bound to a UTC ISO string for SQL.

    - ``YYYY-MM-DD``       -> local calendar day in the archive timezone
      (start 00:00:00 local, or end 23:59:59.999999 local when end=True)
    - full ISO with offset/Z -> that exact instant, converted to UTC
    - naive full ISO        -> interpreted in the archive timezone
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    zone = tz or resolve_tz(None)
    invalid = ValueError(
        f"invalid date filter {value!r}: expected YYYY-MM-DD or an ISO timestamp"
    )
    if len(text) == 10:
        try:
            start, stop = local_day_bounds(text, zone)
        except ValueError as exc:
            raise invalid from exc
        return stop if end else start
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise invalid from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    return dt.astimezone(UTC).isoformat()


def to_local_iso(value: str | None, tz=None) -> str | None:
    """Render a stored UTC ISO timestamp in the archive timezone (with offset)."""
    if not value:
        return None
    dt = parse_iso(value)
    if dt is None:
        return None
    return dt.astimezone(tz or resolve_tz(None)).isoformat()


def _date_range(
    date_from: str | None, date_to: str | None, tz=None,
) -> tuple[str | None, str | None]:
    return (
        normalize_date_bound(date_from, tz, end=False),
        normalize_date_bound(date_to, tz, end=True),
    )


_LOCAL_TS_FIELDS = ("sent_at", "received_at", "deleted_at")


def _row(row, tz=None) -> dict:
    data = dict(row)
    data.pop("raw_json", None)
    data.pop("media_path", None)
    if tz is not None:
        for field_name in _LOCAL_TS_FIELDS:
            if field_name in data:
                data[f"{field_name}_local"] = to_local_iso(data.get(field_name), tz)
    return data


class ArchiveService:
    def __init__(self, store: Store, cfg: Config, engine=None):
        self.store = store
        self.cfg = cfg
        self._engine = engine
        self._engine_lock = threading.Lock()

    @property
    def tz(self) -> tzinfo:
        """Configured archive timezone (config `timezone`, default UTC-safe)."""
        return resolve_tz(getattr(self.cfg, "timezone", None))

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
        date_from, date_to = _date_range(date_from, date_to, self.tz)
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
            "results": [_row(r, tz=self.tz) for r in rows],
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
        date_from, date_to = _date_range(date_from, date_to, self.tz)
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
            item = _row(row, tz=self.tz)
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

    def hybrid_search(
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
        """Hybrid search: FTS5 (bm25) and semantic rankings fused with RRF.

        Read-only, like every query here. Two candidate lists are built with
        identical filters: the full-text list comes from the FTS5 index in
        bm25 order (with the same graceful LIKE fallback as search()) and the
        semantic list from the local embedding index with the ``min_score``
        threshold applied. They are merged with Reciprocal Rank Fusion
        (k=60): each message scores ``sum(1 / (60 + rank))`` over the lists it
        appears in (1-based ranks); ties break by semantic score, then
        sent_at, then internal id, all descending.

        When the semantic index/config is unavailable the response degrades
        gracefully: ``semantic_available: false`` and full-text-only results
        (``fts_rank`` set, ``semantic_rank``/``semantic_score`` null). The
        merged pool is capped at ``max(200, page * page_size * 4)`` candidates
        per list; ``total`` is the deduped pool size and ``total_approximate``
        flags that the cap may have truncated it.
        """
        query = str(q or "").strip()
        if not query:
            raise ValueError("hybrid search query must not be empty")
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        tz = self.tz
        date_from, date_to = _date_range(date_from, date_to, tz)
        pool = max(200, page * page_size * 4)
        filters = dict(
            chat=chat, sender=sender or None, date_from=date_from,
            date_to=date_to, deleted=deleted, kind=kind or None,
            msg_kind=msg_kind or None, has_media=has_media,
        )

        fts_rows = self.store.search(q=query, page=1, page_size=pool, **filters)

        sem_scored: list = []
        sem_info: dict = index_status(self.cfg)
        semantic_available = True
        semantic_error: str | None = None
        try:
            sem_scored, info = semantic_rank(
                self.store, self.cfg, query, min_score=min_score,
                engine=self._get_engine(), **filters,
            )
            sem_info = info
        except SemanticUnavailable as exc:
            semantic_available = False
            semantic_error = str(exc)
        sem_capped = len(sem_scored) > pool
        sem_scored = sem_scored[:pool]

        fts_rank = {int(r["id"]): i for i, r in enumerate(fts_rows, 1)}
        sem_rank: dict[int, int] = {}
        sem_score: dict[int, float] = {}
        for i, (row, score) in enumerate(sem_scored, 1):
            mid = int(row["id"])
            if mid not in sem_rank:
                sem_rank[mid] = i
                sem_score[mid] = float(score)

        rows_by_id: dict[int, dict] = {}
        for r in fts_rows:
            rows_by_id.setdefault(int(r["id"]), dict(r))
        for row, _score in sem_scored:
            rows_by_id.setdefault(int(row["id"]), dict(row))

        rrf_k = 60
        fused = []
        for mid, row in rows_by_id.items():
            fr = fts_rank.get(mid)
            sr = sem_rank.get(mid)
            score = 0.0
            if fr is not None:
                score += 1.0 / (rrf_k + fr)
            if sr is not None:
                score += 1.0 / (rrf_k + sr)
            fused.append((mid, row, score, fr, sr, sem_score.get(mid)))
        fused.sort(
            key=lambda item: (
                item[2],                                            # rrf score
                item[5] if item[5] is not None else float("-inf"),  # semantic score
                str(item[1].get("sent_at") or ""),                  # sent_at
                item[0],                                            # internal id
            ),
            reverse=True,
        )
        total = len(fused)
        total_approximate = len(fts_rows) >= pool or sem_capped

        offset = (page - 1) * page_size
        window = fused[offset:offset + page_size]
        results = []
        for mid, row, score, fr, sr, sc in window:
            item = _row(row, tz=tz)
            item["hybrid_score"] = round(score, 6)
            item["fts_rank"] = fr
            item["semantic_rank"] = sr
            item["semantic_score"] = round(sc, 4) if sc is not None else None
            results.append(item)
        return {
            "query": query,
            "mode": "hybrid",
            "semantic_available": semantic_available,
            "semantic_error": semantic_error,
            "model": str(sem_info.get("model") or self.cfg.semantic.model),
            "dimensions": int(sem_info.get("dimensions") or self.cfg.semantic.dimensions),
            "indexed_messages": int(sem_info.get("indexed_messages") or 0),
            "indexed_at": sem_info.get("indexed_at"),
            "fts_candidates": len(fts_rows),
            "semantic_candidates": len(sem_scored),
            "page": page,
            "page_size": page_size,
            "count": len(results),
            "total": total,
            "total_approximate": total_approximate,
            "results": results,
        }

    def recent(self, limit: int = 60, kind: str | None = None,
               msg_kind: str | None = None, has_media: bool | None = None) -> dict:
        limit = max(1, min(MAX_PAGE_SIZE, int(limit)))
        rows = self.store.recent(
            limit=limit, kind=kind or None, msg_kind=msg_kind or None,
            has_media=has_media,
        )
        return {"count": len(rows), "results": [_row(r, tz=self.tz) for r in rows]}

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
            "messages": [_row(r, tz=self.tz) for r in rows],
        }

    def get_message(self, chat_id: int, msg_id: str) -> dict:
        row = self.store.get_message_row(chat_id, msg_id)
        if row is None:
            raise LookupError(
                f"message {msg_id!r} not found in chat {chat_id}; "
                "use wparchive_search_messages or wparchive_get_chat_messages"
            )
        data = _row(row, tz=self.tz)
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
            data = _row(row, tz=self.tz)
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


    # ------------------------------------------------------------ extras (2/4)
    def extraction_status(self) -> dict:
        return _extraction_status(self.cfg.storage.extract_db_path)

    def search_media_text(self, q: str, page: int = 1, page_size: int = 50) -> dict:
        """Search OCR/PDF text and audio transcripts in the extract sidecar."""
        query = str(q or "").strip()
        if not query:
            raise ValueError("media text search query must not be empty")
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        db = self.cfg.storage.extract_db_path
        rows = list_extractions(db, status="ok", include_text=True)
        def _fold(v: str) -> str:
            return v.replace("İ", "i").replace("I", "ı").casefold().replace("\u0307", "")

        qf = _fold(query)
        matches = [r for r in rows if qf in _fold(str(r.get("text") or ""))]
        total = len(matches)
        offset = (page - 1) * page_size
        window = matches[offset:offset + page_size]
        shas = [str(r["sha256"]) for r in window]
        by_sha: dict[str, list[dict]] = {sha: [] for sha in shas}
        for msg in self.store.messages_for_media_shas(shas):
            sha = str(msg["media_sha256"])
            if sha in by_sha:
                by_sha[sha].append(_row(msg, tz=self.tz))
        results = []
        for r in window:
            text = str(r.get("text") or "")
            item = dict(r)
            item["text"] = text[:2000]
            item["messages"] = by_sha.get(str(r["sha256"]), [])
            results.append(item)
        return {
            "query": query,
            "mode": "media_text",
            "built": bool(rows),
            "page": page,
            "page_size": page_size,
            "count": len(results),
            "total": total,
            "results": results,
        }

    def _task_read(self, fn, fallback):
        try:
            return fn()
        except FileNotFoundError:
            return fallback

    def list_tasks(self, status: str | None = "pending", search: str | None = None,
                   limit: int = 100, offset: int = 0) -> dict:
        limit = max(1, min(1000, int(limit)))
        offset = max(0, int(offset))
        data = self._task_read(
            lambda: {"built": True, "tasks": _list_tasks(
                self.cfg.storage.tasks_db_path, status=status, search=search,
                limit=limit, offset=offset)},
            {"built": False, "tasks": []},
        )
        data["count"] = len(data["tasks"])
        return data

    def upcoming_tasks(self, days: int = 7, include_overdue: bool = True,
                       include_undated: bool = False) -> dict:
        days = max(1, min(365, int(days)))
        tasks = self._task_read(
            lambda: _upcoming_tasks(
                self.cfg.storage.tasks_db_path, days=days,
                include_overdue=include_overdue, include_undated=include_undated,
                timezone=self.cfg.tasks.timezone),
            [],
        )
        return {"days": days, "count": len(tasks), "tasks": tasks}

    def due_tasks(self, window_minutes: int = 60) -> dict:
        window_minutes = max(1, min(1440, int(window_minutes)))
        tasks = self._task_read(
            lambda: _due_tasks(
                self.cfg.storage.tasks_db_path, window_minutes=window_minutes,
                timezone=self.cfg.tasks.timezone),
            [],
        )
        return {"window_minutes": window_minutes, "count": len(tasks), "tasks": tasks}

    def task_stats(self) -> dict:
        return self._task_read(
            lambda: _task_stats(
                self.cfg.storage.tasks_db_path, timezone=self.cfg.tasks.timezone),
            {"built": False, "total": 0, "pending": 0, "done": 0,
             "dismissed": 0, "overdue": 0},
        )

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
            "extraction": self.extraction_status(),
            "tasks": self.task_stats(),
        }
