"""Read-only archive queries shared by the CLI and the MCP server.

Nothing in this module writes to the database or media directory; it only
wraps Store queries and turns sqlite rows into JSON-friendly dictionaries.

Timezone rules: the archive database always stores UTC ISO-8601 timestamps.
Date-only filter bounds (YYYY-MM-DD) mean the local calendar day in the
configured archive timezone (config `timezone`, default Europe/Istanbul);
every result row additionally carries ``*_local`` timestamp fields rendered
in that timezone, next to the original UTC fields.

Row views: every message-returning query accepts ``view``:

- ``"full"``   — all columns of the message row (the historic shape),
- ``"compact"``— the small subset MCP clients usually need (ids, chat,
  sender, kind, timestamps, media sha) with ``text``/``caption`` truncated
  to :data:`MESSAGE_PREVIEW_CHARS` and a ``truncated`` flag.

Query helpers also accept ``include_reactions`` (reactions are excluded by
default above the Store layer) and ``msg_kind`` as a scalar or a list such
as ``["image", "text"]``.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import threading
from collections.abc import Sequence
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config
from .extract import extracted_text
from .extract import extraction_status as _extraction_status
from .extract import kind_for_mime
from .extract import list_extractions
from .tasks import (
    due_tasks as _due_tasks,
    list_tasks as _list_tasks,
    task_stats as _task_stats,
    upcoming_tasks as _upcoming_tasks,
)
from .normalize import mask_jid, parse_iso
from .semantic import EmbeddingEngine, SemanticUnavailable, index_status, semantic_rank
from .store import MESSAGE_KIND_FILTERS, SHA_RE, Store, disk_usage_pct

MAX_PAGE_SIZE = 200
MAX_CONTEXT_WINDOW = 50
DEFAULT_TIMEZONE = "Europe/Istanbul"

# Compact view: text/caption preview length (with a "truncated" flag).
MESSAGE_PREVIEW_CHARS = 500
# get_media_content: default/maximum downscale bound and encoded-size budget.
DEFAULT_MEDIA_MAX_PX = 1200
MAX_MEDIA_MAX_PX = 4000
MIN_MEDIA_MAX_PX = 64
MAX_MEDIA_BYTES = 4 * 1024 * 1024
# get_messages batch size cap.
MAX_BATCH_MSG_IDS = 200
# digest row cap and default line budget.
DIGEST_DEFAULT_LIMIT = 200
DIGEST_MAX_LIMIT = 500
DIGEST_LINE_BODY_CHARS = 220
# search/hybrid snippet length.
SNIPPET_CHARS = 200

log = logging.getLogger("wparchive.service")


class ArchiveValueError(ValueError):
    """ValueError carrying a machine-readable code + fix hint.

    The MCP layer renders these as a structured JSON error payload while the
    CLI/Web keep printing the plain human-readable message.
    """

    def __init__(self, message: str, *, code: str = "invalid_params",
                 fix: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


class ArchiveLookupError(LookupError):
    """LookupError carrying a machine-readable code + fix hint."""

    def __init__(self, message: str, *, code: str = "not_found",
                 fix: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


def turkish_fold(value: str | None) -> str:
    """Case-fold that keeps Turkish dotless/dotted-I matching intact.

    ``İ`` folds to plain ``i``, ``I`` to dotless ``ı`` and the combining dot
    above (left by ``casefold`` after ``İ -> i``) is removed, so "KEDİ" and
    "kedi" compare equal.
    """
    return (
        str(value or "")
        .replace("İ", "i")
        .replace("I", "ı")
        .casefold()
        .replace("\u0307", "")
    )


def snippet_for(text: str | None, query: str, width: int = SNIPPET_CHARS) -> str:
    """A short matching passage around the first query token (pure helper).

    Turkish-aware folding decides where the match is; the returned string is
    at most ``width`` characters plus ellipsis markers, whitespace-collapsed.
    Without a token hit it degrades to the beginning of the text.
    """
    body = " ".join(str(text or "").split())
    if not body:
        return ""
    if len(body) <= width:
        return body
    tokens = [t for t in turkish_fold(query).split() if t]
    folded = turkish_fold(body)
    pos = -1
    for token in tokens:
        idx = folded.find(token)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    if pos < 0:
        return body[: width - 1].rstrip() + "…"
    start = max(0, pos - (width - 3) // 2)
    start = max(0, min(start, len(body) - width))
    end = min(len(body), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(body) else ""
    return f"{prefix}{body[start:end]}{suffix}"


COMPACT_MESSAGE_FIELDS = (
    "id", "chat_id", "msg_id", "chat_jid", "chat_name", "chat_kind",
    "sender_jid", "sender_name", "sent_at", "sent_at_local", "kind",
    "text", "caption", "media_sha256", "media_mime", "is_deleted",
    "deleted_at", "deleted_at_local",
)
# Ranking/context fields that survive compaction so callers can keep using
# them (scores, match passages, target marks).
_COMPACT_PRESERVE_FIELDS = (
    "score", "hybrid_score", "fts_rank", "semantic_rank", "semantic_score",
    "snippet", "is_target", "media_compressed",
)


def compact_message_row(data: dict) -> dict:
    """Reduce one message row dict to the compact view (pure helper)."""
    out = {key: data.get(key) for key in COMPACT_MESSAGE_FIELDS}
    truncated = False
    for field in ("text", "caption"):
        value = out.get(field)
        if isinstance(value, str) and len(value) > MESSAGE_PREVIEW_CHARS:
            out[field] = value[:MESSAGE_PREVIEW_CHARS]
            truncated = True
    out["truncated"] = truncated
    for key in _COMPACT_PRESERVE_FIELDS:
        if key in data:
            out[key] = data[key]
    return out


def validate_msg_kinds(
    msg_kind: str | Sequence[str] | None,
) -> tuple[str, ...] | None:
    """Normalize a scalar/list message-kind filter; raises on unknown kinds."""
    if msg_kind is None:
        return None
    items = [msg_kind] if isinstance(msg_kind, str) else list(msg_kind)
    items = [str(v).strip().lower() for v in items if str(v or "").strip()]
    if not items:
        return None
    unknown = [v for v in items if v not in MESSAGE_KIND_FILTERS]
    if unknown:
        raise ArchiveValueError(
            f"unknown message kind(s): {', '.join(sorted(set(unknown)))}; "
            f"valid kinds: {', '.join(MESSAGE_KIND_FILTERS)}",
            code="invalid_msg_kind",
            fix=f"use one or more of: {', '.join(MESSAGE_KIND_FILTERS)}",
        )
    return tuple(items)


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

    @staticmethod
    def _check_view(view: str | None) -> str:
        """Validate the row view selector ('compact' or 'full')."""
        view = str(view or "full")
        if view not in ("compact", "full"):
            raise ArchiveValueError(
                f"invalid view {view!r}: expected 'compact' or 'full'",
                code="invalid_view",
                fix="pass view='compact' (small rows, truncated text) or view='full'",
            )
        return view

    def _row_view(self, row, view: str) -> dict:
        """JSON-friendly row in the requested view (compact truncates text)."""
        data = _row(row, tz=self.tz)
        return compact_message_row(data) if view == "compact" else data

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
        view: str = "full",
        include_reactions: bool = False,
    ) -> dict:
        """Full-text search. Reactions are excluded by default and results
        carry a ``snippet`` around the matching words when a query is given."""
        view = self._check_view(view)
        kinds = validate_msg_kinds(msg_kind)
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        date_from, date_to = _date_range(date_from, date_to, self.tz)
        query = str(q or "").strip() or None
        rows = self.store.search(
            q=query, chat=chat, sender=sender or None,
            date_from=date_from, date_to=date_to, deleted=deleted,
            kind=kind or None, msg_kind=kinds, has_media=has_media,
            page=page, page_size=page_size,
            include_reactions=include_reactions,
        )
        total = self.store.search_count(
            q=query, chat=chat, sender=sender or None,
            date_from=date_from, date_to=date_to, deleted=deleted,
            kind=kind or None, msg_kind=kinds, has_media=has_media,
            include_reactions=include_reactions,
        )
        results = []
        for r in rows:
            data = _row(r, tz=self.tz)
            if query:
                data["snippet"] = snippet_for(
                    data.get("text") or data.get("caption"), query
                )
            results.append(compact_message_row(data) if view == "compact" else data)
        return {
            "page": page,
            "page_size": page_size,
            "count": len(rows),
            "total": total,
            "results": results,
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
        msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        page: int = 1,
        page_size: int = 50,
        min_score: float | None = None,
        view: str = "full",
        include_reactions: bool = False,
    ) -> dict:
        """Semantic (embedding) search with the same filters as search().

        Read-only: reads the main DB + the separate semantic index and only
        sends the query text to the local embedding server. Requires an index
        built with ``wparchive semantic-index``. Besides message rows, media
        whose indexed OCR/PDF/transcript text matches the query is returned in
        ``media_results`` (score + snippet + the linked filter-matched
        messages); ``total``/``count`` keep counting message results only and
        ``media_total`` counts media hits.
        """
        view = self._check_view(view)
        kinds = validate_msg_kinds(msg_kind)
        if not str(q or "").strip():
            raise ArchiveValueError(
                "semantic search query must not be empty",
                code="empty_query",
                fix="pass a natural-language query, e.g. 'resimde tablo var mi'",
            )
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        date_from, date_to = _date_range(date_from, date_to, self.tz)
        scored, media_hits, info = semantic_rank(
            self.store, self.cfg, q, chat=chat, sender=sender or None,
            date_from=date_from, date_to=date_to, deleted=deleted,
            kind=kind or None, msg_kind=kinds, has_media=has_media,
            min_score=min_score, engine=self._get_engine(),
            include_reactions=include_reactions,
        )
        total = len(scored)
        offset = (page - 1) * page_size
        window = scored[offset:offset + page_size]
        results = []
        for row, score in window:
            item = _row(row, tz=self.tz)
            item["score"] = round(float(score), 4)
            results.append(compact_message_row(item) if view == "compact" else item)
        media_results, media_total = self._media_hit_page(
            media_hits, q.strip(), view, offset, page_size
        )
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
            "media_total": media_total,
            "results": results,
            "media_results": media_results,
        }

    def _media_hit_page(
        self, media_hits: list[dict], query: str, view: str,
        offset: int, limit: int,
    ) -> tuple[list[dict], int]:
        """Format one page of semantic media hits (OCR/transcript matches).

        Each hit carries the media metadata, an OCR/transcript snippet around
        the query and the linked filter-matched messages (citation fields);
        the sidecar text is read lazily for the page window only, read-only.
        """
        window = media_hits[offset:offset + limit]
        shas = [h["sha256"] for h in window]
        links = self._linked_chats(shas) if shas else {}
        results = []
        for hit in window:
            sha = hit["sha256"]
            rec = self.store.get_media(sha)
            extr = extracted_text(self.cfg.storage.extract_db_path, sha) or {}
            results.append({
                "sha256": sha,
                "score": round(float(hit["score"]), 4),
                "kind": extr.get("kind") or kind_for_mime(
                    rec["mime"] if rec else None
                ),
                "mime": rec["mime"] if rec else None,
                "width": rec["width"] if rec else None,
                "height": rec["height"] if rec else None,
                "duration": rec["duration"] if rec else None,
                "extraction_status": extr.get("status", "not_extracted"),
                "snippet": snippet_for(extr.get("text"), query),
                "messages": [self._row_view(r, view) for r in hit.get("messages", [])],
                "linked_chats": links.get(sha, []),
            })
        return results, len(media_hits)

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
        msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        page: int = 1,
        page_size: int = 50,
        min_score: float | None = None,
        view: str = "full",
        include_reactions: bool = False,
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

        Media whose indexed OCR/transcript text matches the query joins the
        semantic candidate list through its newest linked message (so those
        messages rank even when their own text does not match) and is also
        reported in ``media_results`` with score, OCR snippet and citations;
        ``media_total``/``media_candidates`` count media hits.
        """
        view = self._check_view(view)
        kinds = validate_msg_kinds(msg_kind)
        query = str(q or "").strip()
        if not query:
            raise ArchiveValueError(
                "hybrid search query must not be empty",
                code="empty_query",
                fix="pass search words and/or a natural-language query",
            )
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        tz = self.tz
        date_from, date_to = _date_range(date_from, date_to, tz)
        pool = max(200, page * page_size * 4)
        filters = dict(
            chat=chat, sender=sender or None, date_from=date_from,
            date_to=date_to, deleted=deleted, kind=kind or None,
            msg_kind=kinds, has_media=has_media,
        )

        fts_rows = self.store.search(
            q=query, page=1, page_size=pool,
            include_reactions=include_reactions, **filters,
        )

        sem_scored: list = []
        media_hits: list[dict] = []
        sem_info: dict = index_status(self.cfg)
        semantic_available = True
        semantic_error: str | None = None
        try:
            sem_scored, media_hits, info = semantic_rank(
                self.store, self.cfg, query, min_score=min_score,
                engine=self._get_engine(), include_reactions=include_reactions,
                **filters,
            )
            sem_info = info
        except SemanticUnavailable as exc:
            semantic_available = False
            semantic_error = str(exc)

        # Media hits (OCR/transcript) join the semantic candidate list through
        # their newest linked filter-matched message; a message already
        # matched by its own text keeps that entry (no duplicate ranks), and
        # the merged list is re-sorted by cosine score (stable, so the
        # message-text ordering is preserved on ties).
        sem_entries = list(sem_scored)
        claimed_ids = {int(row["id"]) for row, _score in sem_entries}
        for hit in media_hits:
            rep = next(
                (m for m in hit.get("messages", [])
                 if int(m["id"]) not in claimed_ids),
                None,
            )
            if rep is None:
                continue
            claimed_ids.add(int(rep["id"]))
            sem_entries.append((rep, float(hit["score"])))
        sem_entries.sort(key=lambda entry: entry[1], reverse=True)
        sem_capped = len(sem_entries) > pool
        sem_rank_list = sem_entries[:pool]

        fts_rank = {int(r["id"]): i for i, r in enumerate(fts_rows, 1)}
        sem_rank: dict[int, int] = {}
        sem_score: dict[int, float] = {}
        for i, (row, score) in enumerate(sem_rank_list, 1):
            mid = int(row["id"])
            if mid not in sem_rank:
                sem_rank[mid] = i
                sem_score[mid] = float(score)

        rows_by_id: dict[int, dict] = {}
        for r in fts_rows:
            rows_by_id.setdefault(int(r["id"]), dict(r))
        for row, _score in sem_rank_list:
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
            item["snippet"] = snippet_for(
                item.get("text") or item.get("caption"), query
            )
            results.append(compact_message_row(item) if view == "compact" else item)
        media_results, media_total = self._media_hit_page(
            media_hits, query, view, offset, page_size
        )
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
            "semantic_candidates": len(sem_rank_list),
            "media_candidates": len(media_hits),
            "page": page,
            "page_size": page_size,
            "count": len(results),
            "total": total,
            "total_approximate": total_approximate,
            "results": results,
            "media_total": media_total,
            "media_results": media_results,
        }

    def recent(
        self, limit: int = 60, kind: str | None = None,
        msg_kind: str | Sequence[str] | None = None, has_media: bool | None = None,
        view: str = "full", include_reactions: bool = False,
    ) -> dict:
        view = self._check_view(view)
        kinds = validate_msg_kinds(msg_kind)
        limit = max(1, min(MAX_PAGE_SIZE, int(limit)))
        rows = self.store.recent(
            limit=limit, kind=kind or None, msg_kind=kinds,
            has_media=has_media, include_reactions=include_reactions,
        )
        return {
            "count": len(rows),
            "results": [self._row_view(r, view) for r in rows],
        }

    def list_chats(self, kind: str | None = None) -> dict:
        rows = self.store.list_chats(kind=kind or None)
        return {"count": len(rows), "chats": [dict(r) for r in rows]}

    def get_chat_messages(
        self, chat_id: int, page: int = 1,
        page_size: int = 50, msg_kind: str | Sequence[str] | None = None,
        has_media: bool | None = None,
        view: str = "full", include_reactions: bool = False,
    ) -> dict:
        view = self._check_view(view)
        kinds = validate_msg_kinds(msg_kind)
        chat = self.store.get_chat(chat_id)
        if chat is None:
            raise ArchiveLookupError(
                f"chat {chat_id} not found; use wparchive_list_chats to find valid chat ids",
                code="chat_not_found",
                fix="use wparchive_list_chats or wparchive_resolve_chat to find valid chat ids",
            )
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        rows = self.store.chat_messages(
            chat_id, page=page, page_size=page_size,
            msg_kind=kinds, has_media=has_media,
            include_reactions=include_reactions,
        )
        return {
            "chat": dict(chat),
            "page": page,
            "page_size": page_size,
            "count": len(rows),
            "messages": [self._row_view(r, view) for r in rows],
        }

    def get_message(self, chat_id: int, msg_id: str,
                    view: str = "full") -> dict:
        """One message by (chat_id, msg_id) plus media/extraction enrichment.

        Enrichment (always present when the message carries media):
        ``media`` metadata dict, ``ocr_text`` (extracted text or null),
        ``extraction_status`` (ok/empty/error/skipped/not_extracted) and
        ``linked_chats`` (which chats reference the media).
        """
        view = self._check_view(view)
        row = self.store.get_message_row(chat_id, msg_id)
        if row is None:
            raise ArchiveLookupError(
                f"message {msg_id!r} not found in chat {chat_id}; "
                "use wparchive_search_messages or wparchive_get_chat_messages",
                code="message_not_found",
                fix="use wparchive_search_messages or wparchive_get_chat_messages "
                    "to find the message, then retry with its chat_id and msg_id",
            )
        data = _row(row, tz=self.tz)
        compact = compact_message_row(data) if view == "compact" else data
        sha = data.get("media_sha256")
        if sha:
            compact.update(self._media_enrichment(str(sha)))
            rec = self.store.get_media(sha)
            if rec is not None:
                compact["media"] = self._media_record(rec)
        return compact

    def get_conversation_context(
        self, chat_id: int, msg_id: str, before: int = 10, after: int = 10,
        view: str = "full", include_reactions: bool = False,
        exclude_kinds: Sequence[str] | None = None,
    ) -> dict:
        """One message plus the messages immediately around it.

        The window is `before` messages preceding and `after` messages
        following the target, in strict chronological order (sent_at, then
        internal id as tie-breaker); ordering compares stored ISO-8601
        ``sent_at`` strings, which the normalizer writes in a single UTC
        ``+00:00`` format. before/after are clamped to 0..50 and the
        effective values are reported in the response. Read-only.

        ``exclude_kinds`` (default ``["reaction"]`` unless
        ``include_reactions``) is applied inside the window queries so the
        before/after counts match the returned messages.
        """
        view = self._check_view(view)
        chat = self.store.get_chat(chat_id)
        if chat is None:
            raise ArchiveLookupError(
                f"chat {chat_id} not found; use wparchive_list_chats to find valid chat ids",
                code="chat_not_found",
                fix="use wparchive_list_chats or wparchive_resolve_chat to find valid chat ids",
            )
        target = self.store.get_message_row(chat_id, msg_id)
        if target is None:
            raise ArchiveLookupError(
                f"message {msg_id!r} not found in chat {chat_id}; "
                "use wparchive_search_messages or wparchive_get_chat_messages",
                code="message_not_found",
                fix="use wparchive_search_messages or wparchive_get_chat_messages "
                    "to find the message, then retry with its chat_id and msg_id",
            )
        excluded = tuple(validate_msg_kinds(exclude_kinds) or ())
        if excluded and "reaction" in excluded and include_reactions:
            raise ArchiveValueError(
                "exclude_kinds includes 'reaction' but include_reactions is true",
                code="conflicting_filters",
                fix="either drop 'reaction' from exclude_kinds or set include_reactions=false",
            )
        effective_excluded = set(excluded)
        if not include_reactions:
            effective_excluded.add("reaction")
        before = max(0, min(MAX_CONTEXT_WINDOW, int(before)))
        after = max(0, min(MAX_CONTEXT_WINDOW, int(after)))
        before_rows, after_rows = self.store.context_messages(
            chat_id, target["sent_at"], target["id"], before, after,
            include_reactions=include_reactions, exclude_kinds=excluded,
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
            return compact_message_row(data) if view == "compact" else data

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
            "excluded_kinds": sorted(effective_excluded),
            "messages": messages,
        }

    def get_messages(
        self, chat_id: int, msg_ids: Sequence[str],
        view: str = "full", include_reactions: bool = False,
    ) -> dict:
        """Batch fetch several messages of one chat, in the requested order.

        Missing ids are reported in ``missing`` (order preserved); reactions
        rows are returned only when explicitly requested via ``msg_ids``
        because this is an id lookup, not a filtered listing.
        """
        view = self._check_view(view)
        chat = self.store.get_chat(chat_id)
        if chat is None:
            raise ArchiveLookupError(
                f"chat {chat_id} not found; use wparchive_list_chats to find valid chat ids",
                code="chat_not_found",
                fix="use wparchive_list_chats or wparchive_resolve_chat to find valid chat ids",
            )
        ids = [str(m).strip() for m in (msg_ids or []) if str(m).strip()]
        if not ids:
            raise ArchiveValueError(
                "msg_ids must be a non-empty list of message ids",
                code="empty_msg_ids",
                fix="collect msg_id values from wparchive_search_messages or "
                    "wparchive_get_chat_messages results",
            )
        if len(ids) > MAX_BATCH_MSG_IDS:
            raise ArchiveValueError(
                f"too many msg_ids ({len(ids)}); max {MAX_BATCH_MSG_IDS} per call",
                code="too_many_ids",
                fix=f"split the request into batches of at most {MAX_BATCH_MSG_IDS} ids",
            )
        rows = self.store.get_messages_by_ids(chat_id, ids)
        found: set[str] = set()
        messages = []
        for r in rows:
            data = _row(r, tz=self.tz)
            for key, value in (
                ("chat_jid", chat["jid"]), ("chat_name", chat["name"]),
                ("chat_kind", chat["kind"]),
            ):
                data.setdefault(key, value)
            found.add(str(data["msg_id"]))
            messages.append(compact_message_row(data) if view == "compact" else data)
        missing = [m for m in dict.fromkeys(ids) if m not in found]
        return {
            "chat": dict(chat),
            "requested": len(ids),
            "count": len(messages),
            "missing": missing,
            "messages": messages,
        }

    # --------------------------------------------------------------- media
    def _media_record(self, rec) -> dict:
        """Media row dict with the resolved absolute path + existence flag."""
        data = dict(rec)
        resolved = self.cfg.storage.resolve_media_path(data["path"])
        data["path"] = str(resolved)
        data["exists"] = resolved.is_file()
        return data

    def _linked_chats(self, shas: Sequence[str]) -> dict[str, list[dict]]:
        """Distinct chats referencing each media sha256 (group vs DM aware)."""
        links = self.store.chats_for_media_shas([str(s) for s in shas])
        return {
            sha: [
                {"id": int(c["id"]), "name": c["name"], "jid": c["jid"],
                 "kind": c["kind"]}
                for c in rows
            ]
            for sha, rows in links.items()
        }

    def _media_enrichment(self, sha: str) -> dict:
        """Extraction sidecar status/text + linked chats for one media sha."""
        row = extracted_text(self.cfg.storage.extract_db_path, sha)
        if row is None:
            return {
                "ocr_text": None,
                "extraction_status": "not_extracted",
                "linked_chats": self._linked_chats([sha]).get(sha, []),
            }
        status = str(row.get("status") or "not_extracted")
        if status == "ok":
            ocr_text = str(row.get("text") or "")
        elif status == "empty":
            ocr_text = ""
        else:
            ocr_text = None
        return {
            "ocr_text": ocr_text,
            "extraction_status": status,
            "linked_chats": self._linked_chats([sha]).get(sha, []),
        }

    def get_media_text(self, sha256: str) -> dict:
        """OCR/extracted text + metadata for one media sha256.

        Returns the extraction sidecar row (status ok/empty/error/skipped or
        ``not_extracted`` when the media has never been processed), the media
        record, the archive messages referencing it and the distinct linked
        chats. Read-only over the main DB and the sidecar.
        """
        sha = str(sha256 or "").strip().lower()
        if not SHA_RE.match(sha):
            raise ArchiveValueError(
                f"invalid media sha256 {sha256!r}: expected 64 lowercase hex chars",
                code="invalid_sha256",
                fix="copy sha256 from the media_sha256 field of a message result "
                    "or from wparchive_search_media_text results",
            )
        rec = self.store.get_media(sha)
        if rec is None:
            raise ArchiveLookupError(
                f"media {sha!r} not found in the archive",
                code="media_not_found",
                fix="use the media_sha256 field of message results or "
                    "wparchive_search_media_text to find archived media",
            )
        row = extracted_text(self.cfg.storage.extract_db_path, sha)
        if row is None:
            status, ocr_text, detail = "not_extracted", None, {}
            hint = (
                "media has not been extracted yet; run: "
                "python -m wparchive extract --sha " + sha
            )
        else:
            status = str(row.get("status") or "not_extracted")
            if status == "ok":
                ocr_text = str(row.get("text") or "")
            elif status == "empty":
                ocr_text = ""
            else:
                ocr_text = None
            detail = {
                key: row.get(key)
                for key in ("kind", "engine", "lang", "chars", "error", "updated_at")
            }
            hint = None
            if status == "error":
                hint = f"extraction failed: {row.get('error')}; retry with: python -m wparchive extract --sha {sha} --retry-errors"
            elif status == "skipped":
                hint = f"extraction skipped: {row.get('error')}"
        messages = [_row(m, tz=self.tz) for m in self.store.messages_for_media_shas([sha])]
        return {
            "sha256": sha,
            "extraction_status": status,
            "ocr_text": ocr_text,
            "extraction": detail,
            "hint": hint,
            "media": self._media_record(rec),
            "linked_chats": self._linked_chats([sha]).get(sha, []),
            "messages": messages,
        }

    def get_media_content(self, sha256: str, max_px: int | None = None) -> dict:
        """Vision-ready image content for one media sha256.

        Reads the archived image file (only image/* mime types), downscales
        so the longest side is at most ``max_px`` (never upscales, default
        :data:`DEFAULT_MEDIA_MAX_PX`), re-encodes to JPEG (PNG when the image
        has transparency) and bounds the encoded payload to
        :data:`MAX_MEDIA_BYTES` by halving ``max_px`` if needed. Returns a
        base64 payload plus dimension/truncation metadata and the usual media
        enrichment; the MCP layer turns it into a real image content block.
        """
        sha = str(sha256 or "").strip().lower()
        if not SHA_RE.match(sha):
            raise ArchiveValueError(
                f"invalid media sha256 {sha256!r}: expected 64 lowercase hex chars",
                code="invalid_sha256",
                fix="copy sha256 from the media_sha256 field of a message result "
                    "or from wparchive_search_media_text results",
            )
        rec = self.store.get_media(sha)
        if rec is None:
            raise ArchiveLookupError(
                f"media {sha!r} not found in the archive",
                code="media_not_found",
                fix="use the media_sha256 field of message results or "
                    "wparchive_search_media_text to find archived media",
            )
        mime = str(rec["mime"] or "").strip().lower()
        if not mime.startswith("image/"):
            raise ArchiveValueError(
                f"media {sha} is {rec['mime'] or 'unknown mime'}, not an image; "
                "wparchive_get_media_content returns vision-ready image content only",
                code="unsupported_media",
                fix="use wparchive_get_media for path/metadata of audio, video "
                    "and document files, and wparchive_get_media_text for their "
                    "extracted text",
            )
        media = self._media_record(rec)
        path = Path(media["path"])
        if not path.is_file():
            raise ArchiveLookupError(
                f"media file missing on disk: {path}",
                code="media_file_missing",
                fix="the archive is missing this file; re-run 'python -m wparchive "
                    "run' media sync or check the storage root in config",
            )
        try:
            max_px = int(max_px) if max_px not in (None, "", 0) else DEFAULT_MEDIA_MAX_PX
        except (TypeError, ValueError) as exc:
            raise ArchiveValueError(
                f"invalid max_px {max_px!r}: expected an integer",
                code="invalid_max_px",
                fix="pass an integer pixel bound between "
                    f"{MIN_MEDIA_MAX_PX} and {MAX_MEDIA_MAX_PX}",
            ) from exc
        max_px = max(MIN_MEDIA_MAX_PX, min(MAX_MEDIA_MAX_PX, max_px))
        try:
            from PIL import Image  # noqa: PLC0415 - optional at import time
        except Exception as exc:  # noqa: BLE001 - Pillow missing/broken
            raise ArchiveValueError(
                f"image decoding requires Pillow: {exc}",
                code="missing_dependency",
                fix="install Pillow into the wparchive venv (pip install pillow)",
            ) from exc
        try:
            with Image.open(path) as img:
                img.load()
                orig_size = img.size
                has_alpha = img.mode in ("RGBA", "LA") or (
                    img.mode == "P" and "transparency" in img.info
                )
                base = img.copy()  # thumbnail() mutates in place; keep original
        except Exception as exc:  # noqa: BLE001 - corrupt/oversized/undecodable
            raise ArchiveValueError(
                f"could not decode image {path}: {type(exc).__name__}: {exc}",
                code="media_decode_failed",
                fix="the stored file may be corrupt or too large; use "
                    "wparchive_get_media for the raw file path instead",
            ) from exc

        def _encode(im, fmt: str, quality: int | None = None) -> bytes:
            buf = io.BytesIO()
            if quality is not None:
                im.save(buf, format=fmt, quality=quality)
            else:
                im.save(buf, format=fmt)
            return buf.getvalue()

        work = base
        current_max = max_px
        for attempt in range(4):
            if attempt:
                work = base.copy()
            if max(work.size) > current_max:
                # thumbnail() only ever shrinks (never upscales)
                work.thumbnail((current_max, current_max), Image.LANCZOS)
            if has_alpha:
                data, fmt, out_mime = _encode(work, "PNG"), "PNG", "image/png"
            else:
                data = _encode(work.convert("RGB"), "JPEG", quality=85)
                fmt, out_mime = "JPEG", "image/jpeg"
            if len(data) <= MAX_MEDIA_BYTES:
                break
            current_max = max(MIN_MEDIA_MAX_PX, current_max // 2)
        width, height = work.size

        data_b64 = base64.b64encode(data).decode("ascii")
        result = {
            "sha256": sha,
            "data": data_b64,
            "mime_type": out_mime,
            "format": fmt,
            "width": int(width),
            "height": int(height),
            "orig_width": int(orig_size[0]),
            "orig_height": int(orig_size[1]),
            "max_px": max_px,
            "bytes": len(data),
            "resized": (width, height) != tuple(orig_size),
            "media": media,
            "linked_chats": self._linked_chats([sha]).get(sha, []),
        }
        result.update({
            key: value for key, value in self._media_enrichment(sha).items()
            if key != "linked_chats"
        })
        return result

    def get_media(self, sha256: str) -> dict:
        rec = self.store.get_media(sha256)
        if rec is None:
            raise ArchiveLookupError(
                f"media {sha256!r} not found",
                code="media_not_found",
                fix="use the media_sha256 field of message results or "
                    "wparchive_search_media_text to find archived media",
            )
        data = self._media_record(rec)
        data.update(self._media_enrichment(str(sha256)))
        return data

    def list_senders(self, limit: int = 300) -> dict:
        limit = max(1, min(1000, int(limit)))
        rows = self.store.list_senders(limit=limit)
        return {"count": len(rows), "senders": [dict(r) for r in rows]}


    # ------------------------------------------------------------ extras (2/4)
    def extraction_status(self) -> dict:
        return _extraction_status(self.cfg.storage.extract_db_path)

    def search_media_text(self, q: str, page: int = 1, page_size: int = 50) -> dict:
        """Search OCR/PDF text and audio transcripts in the extract sidecar.

        Caption-aware: the linked messages' captions are matched with the
        same Turkish-aware fold, so an image is found by its caption even
        when the OCR text is missing or garbled. OCR and caption matches are
        merged without duplicates and each result reports its
        ``match_sources`` (``ocr``/``caption``), a ``snippet`` around the
        match, media metadata and the distinct linked chats.
        """
        query = str(q or "").strip()
        if not query:
            raise ArchiveValueError(
                "media text search query must not be empty",
                code="empty_query",
                fix="pass words or a phrase to find in OCR/PDF/transcript text "
                    "or in media captions",
            )
        page = max(1, int(page))
        page_size = max(1, min(MAX_PAGE_SIZE, int(page_size)))
        db = self.cfg.storage.extract_db_path
        rows = list_extractions(db, status="ok", include_text=True)
        qf = turkish_fold(query)
        # Word tokens ignore punctuation/spacing variants ("2.sınav" vs
        # "2. sınav"); exact folded substring still wins when present.
        qtokens = re.findall(r"\w+", qf, re.UNICODE)

        def _matches(folded: str) -> bool:
            """Exact folded substring, or every query token present (AND)."""
            return qf in folded or all(t in folded for t in qtokens)

        ocr_shas: list[str] = []
        text_by_sha: dict[str, str] = {}
        for r in rows:
            text = str(r.get("text") or "")
            text_by_sha[str(r["sha256"])] = text
            if _matches(turkish_fold(text)):
                ocr_shas.append(str(r["sha256"]))

        # Caption matches: fold the linked messages' captions in Python so
        # Turkish I/ı/İ behave like the OCR text search above.
        caption_shas: list[str] = []
        caption_by_sha: dict[str, str] = {}
        for m in self.store.media_caption_candidates():
            sha = str(m["media_sha256"])
            if sha in caption_by_sha:
                continue
            hay = turkish_fold(m["caption"]) + "\n" + turkish_fold(m["text"] or "")
            if _matches(hay):
                caption_by_sha[sha] = str(m["caption"] or "")
                if sha not in text_by_sha or not _matches(
                    turkish_fold(text_by_sha[sha])
                ):
                    caption_shas.append(sha)

        merged: list[str] = []
        for sha in ocr_shas + caption_shas:
            if sha not in merged:
                merged.append(sha)
        total = len(merged)
        offset = (page - 1) * page_size
        window = merged[offset:offset + page_size]
        shas = [sha for sha in window]
        by_sha: dict[str, list[dict]] = {sha: [] for sha in shas}
        for msg in self.store.messages_for_media_shas(shas):
            sha = str(msg["media_sha256"])
            if sha in by_sha:
                by_sha[sha].append(_row(msg, tz=self.tz))
        links = self._linked_chats(shas)
        row_by_sha = {str(r["sha256"]): r for r in rows}
        results = []
        for sha in window:
            extr = row_by_sha.get(sha)
            media = self.store.get_media(sha)
            sources: list[str] = []
            if sha in ocr_shas:
                sources.append("ocr")
            if sha in caption_shas:
                sources.append("caption")
            messages = by_sha.get(sha, [])
            caption = caption_by_sha.get(sha, "")
            if "ocr" in sources:
                snippet_text = text_by_sha.get(sha, "")
            elif messages:
                m0 = messages[0]
                snippet_text = caption or m0.get("caption") or m0.get("text") or ""
            else:
                snippet_text = caption
            kind = (extr or {}).get("kind") or kind_for_mime(media["mime"] if media else None)
            item = {
                "sha256": sha,
                "kind": kind,
                "mime": media["mime"] if media else None,
                "width": media["width"] if media else None,
                "height": media["height"] if media else None,
                "duration": media["duration"] if media else None,
                "orig_size": media["orig_size"] if media else None,
                "stored_size": media["stored_size"] if media else None,
                "match_sources": sources,
                "snippet": snippet_for(snippet_text, query),
                "extraction_status": (extr or {}).get("status", "not_extracted"),
                "chars": (extr or {}).get("chars"),
                "updated_at": (extr or {}).get("updated_at"),
                "text": (str((extr or {}).get("text") or ""))[:2000],
                "caption": caption or None,
                "messages": messages,
                "linked_chats": links.get(sha, []),
            }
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

    # -------------------------------------------------- what's new / digest
    def _chat_matches(self, query: str) -> list[dict]:
        """Ranked fuzzy matches for one chat query (Turkish-aware fold).

        Scoring (higher is better): exact id, exact jid, exact name, name
        prefix, all-tokens-in-name, name substring, all-tokens-in-jid, jid
        substring, then every token found somewhere in name+jid. Ties prefer
        the chattier and more recently active chat.
        """
        q = turkish_fold(query)
        if not q:
            return []
        tokens = [t for t in q.split() if t]
        scored: list[tuple[int, int, str, dict]] = []
        for row in self.store.list_chats():
            chat = dict(row)
            name = str(chat.get("name") or "")
            jid = str(chat.get("jid") or "")
            fname, fjid = turkish_fold(name), turkish_fold(jid)
            score = 0
            if q == str(chat.get("id")):
                score = 1000
            elif jid and q == fjid:
                score = 950
            elif name and q == fname:
                score = 900
            elif name and fname.startswith(q):
                score = 800
            elif tokens and all(t in fname for t in tokens):
                score = 700
            elif name and q in fname:
                score = 600
            elif tokens and all(t in fjid for t in tokens):
                score = 500
            elif jid and q in fjid:
                score = 400
            elif tokens and all(t in fname or t in fjid for t in tokens):
                score = 300
            if score:
                scored.append((
                    score, int(chat.get("n_messages") or 0),
                    str(chat.get("last_at") or ""), chat,
                ))
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        matches = []
        for score, _n, _last, chat in scored:
            chat["score"] = score
            chat["display_name"] = chat.get("name") or chat.get("jid")
            matches.append(chat)
        return matches

    def resolve_chat(self, query: str, limit: int = 8) -> dict:
        """Fuzzy chat resolution by name / jid / id for MCP clients.

        Returns ranked matches with id, name, jid, kind, message count, last
        message time (UTC + local) and the most recent sender. Raises
        ``chat_not_found`` when nothing matches, so callers can fall back to
        ``wparchive_list_chats``.
        """
        query = str(query or "").strip()
        if not query:
            raise ArchiveValueError(
                "chat query must not be empty",
                code="empty_query",
                fix="pass a chat name, jid or numeric id; use wparchive_list_chats "
                    "for the full list",
            )
        matches = self._chat_matches(query)
        if not matches:
            raise ArchiveLookupError(
                f"no archived chat matches {query!r}; use wparchive_list_chats "
                "to browse all chats",
                code="chat_not_found",
                fix="use wparchive_list_chats and copy the exact chat id or jid",
            )
        take = matches[: max(1, min(20, int(limit)))]
        senders = self.store.last_senders_for_chats([m["id"] for m in take])
        out = []
        for m in take:
            sender = senders.get(int(m["id"]))
            item = {
                "id": int(m["id"]),
                "name": m.get("name"),
                "display_name": m.get("display_name"),
                "jid": m.get("jid"),
                "kind": m.get("kind"),
                "n_messages": m.get("n_messages"),
                "last_at": m.get("last_at"),
                "last_at_local": to_local_iso(m.get("last_at"), self.tz),
                "last_sender_name": sender["sender_name"] if sender else None,
                "last_sender_jid": sender["sender_jid"] if sender else None,
                "score": m.get("score"),
            }
            out.append(item)
        return {"query": query, "count": len(out), "matches": out}

    def _resolve_chat_selector(self, value) -> tuple[str, int | str, dict]:
        """One chat filter value -> ('id'|'jid', value, chat row).

        Accepts a numeric id, a full jid, or a fuzzy name (best match via
        :meth:`resolve_chat`); raises ``chat_not_found`` otherwise.
        """
        text = str(value or "").strip()
        if not text:
            raise ArchiveValueError(
                "chat filter value must not be empty",
                code="invalid_params",
                fix="pass a chat id, jid or name; use wparchive_resolve_chat "
                    "to resolve names",
            )
        if text.isdigit():
            chat = self.store.get_chat(int(text))
            if chat is None:
                raise ArchiveLookupError(
                    f"chat {text} not found; use wparchive_list_chats to find valid chat ids",
                    code="chat_not_found",
                    fix="use wparchive_list_chats or wparchive_resolve_chat to find valid chat ids",
                )
            return "id", int(text), dict(chat)
        if "@" in text:
            chat = self.store.get_chat_by_jid(text)
            if chat is None:
                raise ArchiveLookupError(
                    f"chat jid {text!r} not found; use wparchive_list_chats to find valid chat jids",
                    code="chat_not_found",
                    fix="use wparchive_list_chats or wparchive_resolve_chat to find valid chat ids",
                )
            return "jid", text, dict(chat)
        matches = self._chat_matches(text)
        if not matches:
            raise ArchiveLookupError(
                f"chat {text!r} not found; use wparchive_resolve_chat or "
                "wparchive_list_chats to find the right chat",
                code="chat_not_found",
                fix="use wparchive_resolve_chat with a part of the chat name, "
                    "or wparchive_list_chats for the full list",
            )
        best = matches[0]
        return "id", int(best["id"]), best

    def _digest_line(self, data: dict, show_chat: bool) -> str:
        """One compact line for digest output (Turkish markers kept)."""
        when = (to_local_iso(data.get("sent_at"), self.tz)
                or data.get("sent_at") or "?")[11:16]
        sender = data.get("sender_name") or (
            mask_jid(data.get("sender_jid")) if data.get("sender_jid") else "?"
        )
        body = " ".join(str(data.get("text") or data.get("caption") or "").split())
        if len(body) > DIGEST_LINE_BODY_CHARS:
            body = body[: DIGEST_LINE_BODY_CHARS - 1].rstrip() + "…"
        prefix = ""
        if show_chat:
            chat = data.get("chat_name") or data.get("chat_jid") or data.get("chat_id")
            prefix = f"{chat} · "
        flag = "[silindi] " if data.get("is_deleted") else ""
        media = ""
        if data.get("media_sha256"):
            media = " [medya]"
        return f"{when} {prefix}{sender}: {flag}{body}{media}".rstrip()

    def digest(
        self,
        since: str | None = None,
        chat: str | int | None = None,
        chats: Sequence[str | int] | None = None,
        kinds: str | Sequence[str] | None = None,
        max_chars: int = 4000,
        include_reactions: bool = False,
        until: str | None = None,
        since_message_id: str | None = None,
        limit: int = DIGEST_DEFAULT_LIMIT,
    ) -> dict:
        """Compact "what's new" digest since a timestamp/date (read-only).

        ``since``/``until`` accept YYYY-MM-DD (that local calendar day in the
        archive timezone) or full ISO timestamps. ``chat``/``chats`` accept
        ids, jids or (fuzzy) names resolved via :meth:`resolve_chat`.
        ``kinds`` filters message kinds (e.g. ``["image", "text"]``).
        Reactions and empty system rows are excluded by default.

        ``since_message_id`` turns the result into "strictly after that
        message": it is resolved inside the single selected ``chat`` and the
        lower time bound is replaced by the (sent_at, id) cursor, so "after
        the last message I saw" works without a persistent read state.

        Returns one-line summaries (``lines``), the matching compact message
        rows, ``total``/``truncated`` flags and a ``next_cursor`` the caller
        can pass back as ``since_message_id`` to continue reading.
        """
        tz = self.tz
        selectors = ([chat] if chat not in (None, "") else []) + list(chats or [])
        if not selectors and since_message_id:
            raise ArchiveValueError(
                "since_message_id requires exactly one chat: pass chat=<id|jid|name>",
                code="invalid_cursor",
                fix="pass the chat that contains since_message_id, e.g. chat=<id>",
            )
        resolved: list[tuple[str, int | str, dict]] = [
            self._resolve_chat_selector(v) for v in selectors
        ]
        unique_ids = {(kind, val) for kind, val, _ in resolved}
        if since_message_id and len(unique_ids) != 1:
            raise ArchiveValueError(
                "since_message_id requires exactly one chat; "
                f"{len(unique_ids)} chats matched the chat filters",
                code="invalid_cursor",
                fix="pass a single chat=<id|jid|name> together with since_message_id",
            )
        chat_ids = [val for kind, val, _ in resolved if kind == "id"]
        chat_jids = [val for kind, val, _ in resolved if kind == "jid"]

        cursor_sent_at: str | None = None
        cursor_id: int | None = None
        date_from = normalize_date_bound(since, tz, end=False) if since else None
        date_to = normalize_date_bound(until, tz, end=True) if until else None
        if since_message_id:
            chat_id = next(val for kind, val, _ in resolved if kind == "id")
            target = self.store.get_message_row(int(chat_id), str(since_message_id))
            if target is None:
                raise ArchiveLookupError(
                    f"message {since_message_id!r} not found in chat {chat_id}; "
                    "use wparchive_get_chat_messages to list message ids",
                    code="message_not_found",
                    fix="use wparchive_get_chat_messages on the same chat and "
                        "copy a msg_id for the cursor",
                )
            # The cursor replaces the time lower bound (strictly after it).
            cursor_sent_at, cursor_id = target["sent_at"], int(target["id"])
            date_from = None
        kinds_tuple = validate_msg_kinds(kinds)

        limit = max(1, min(DIGEST_MAX_LIMIT, int(limit)))
        rows = self.store.digest_messages(
            chat_ids=chat_ids or None, chat_jids=chat_jids or None,
            date_from=date_from, date_to=date_to, kinds=kinds_tuple,
            include_reactions=include_reactions, skip_empty=True,
            cursor_sent_at=cursor_sent_at, cursor_id=cursor_id, limit=limit,
        )
        total = self.store.digest_count(
            chat_ids=chat_ids or None, chat_jids=chat_jids or None,
            date_from=date_from, date_to=date_to, kinds=kinds_tuple,
            include_reactions=include_reactions, skip_empty=True,
            cursor_sent_at=cursor_sent_at, cursor_id=cursor_id,
        )

        budget = max(100, int(max_chars))
        lines: list[str] = []
        included: list[dict] = []
        used = 0
        multiple = len({r["chat_id"] for r in rows}) > 1
        for r in rows:
            data = _row(r, tz=tz)
            line = self._digest_line(data, show_chat=multiple)
            extra = len(line) + (1 if lines else 0)
            if included and used + extra > budget:
                break
            lines.append(line)
            included.append(data)
            used += extra
        next_cursor = None
        if included:
            last = included[-1]
            next_cursor = {
                "chat_id": int(last["chat_id"]),
                "msg_id": str(last["msg_id"]),
                "sent_at": str(last["sent_at"]),
                "id": int(last["id"]),
            }
        return {
            "since": since,
            "until": until,
            "since_message_id": since_message_id,
            "chats": [
                {"id": int(c["id"]), "name": c["name"], "jid": c["jid"],
                 "kind": c["kind"]}
                for _k, _v, c in resolved
            ],
            "date_from": date_from,
            "date_to": date_to,
            "count": len(included),
            "total": total,
            "truncated": (total > len(included)) or (total > 0 and len(included) < len(rows)),
            "max_chars": budget,
            "lines": lines,
            "messages": [compact_message_row(d) for d in included],
            "next_cursor": next_cursor,
        }

    def _task_read(self, fn, fallback):
        try:
            return fn()
        except FileNotFoundError:
            return fallback

    @staticmethod
    def _enrich_tasks(data: dict, chats_by_id: dict[int, dict]) -> dict:
        """Attach source chat kind/jid (and name) to task rows for the Pi
        DM-approval extension; manual tasks keep nulls."""
        for t in data.get("tasks") or []:
            sid = t.get("source_chat_id")
            chat = chats_by_id.get(int(sid)) if sid else None
            t["source_chat_kind"] = chat["kind"] if chat else None
            t["source_chat_jid"] = chat["jid"] if chat else None
            if not t.get("source_chat_name"):
                t["source_chat_name"] = chat["name"] if chat else None
        return data

    def _chats_for_tasks(self, tasks: list[dict]) -> dict[int, dict]:
        ids = [int(t["source_chat_id"]) for t in tasks or [] if t.get("source_chat_id")]
        return {k: dict(v) for k, v in self.store.chats_by_ids(ids).items()}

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
        return self._enrich_tasks(data, self._chats_for_tasks(data["tasks"]))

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
        data = {"days": days, "count": len(tasks), "tasks": tasks}
        return self._enrich_tasks(data, self._chats_for_tasks(tasks))

    def due_tasks(self, window_minutes: int = 60) -> dict:
        window_minutes = max(1, min(1440, int(window_minutes)))
        tasks = self._task_read(
            lambda: _due_tasks(
                self.cfg.storage.tasks_db_path, window_minutes=window_minutes,
                timezone=self.cfg.tasks.timezone),
            [],
        )
        data = {"window_minutes": window_minutes, "count": len(tasks), "tasks": tasks}
        return self._enrich_tasks(data, self._chats_for_tasks(tasks))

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
