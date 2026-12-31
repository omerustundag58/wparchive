"""Turkish daily/weekly briefings from the read-only archive (no LLM).

Everything here is deterministic template work over the existing read-only
service queries (:meth:`~wparchive.service.ArchiveService.digest`,
:meth:`~wparchive.service.ArchiveService.stats`,
:meth:`~wparchive.service.ArchiveService.upcoming_tasks`, extraction status).
No embeddings, no network, no model calls.

Timezone rules mirror :mod:`wparchive.service`: the archive stores UTC and a
briefing covers *local calendar* day(s) in the configured archive timezone
(``timezone`` argument overrides the config value for one call).  The result
carries both the UTC bounds used for SQL filtering and local renderings.

Writes: :func:`build_briefing` and :func:`render_briefing_text` never write
anything.  The optional :func:`save_briefing` persists the JSON payload in a
dedicated sidecar (``<storage root>/briefings/briefings.sqlite``); the main
archive DB and the media directory are never touched.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .normalize import mask_jid, parse_iso
from .service import resolve_tz

__all__ = [
    "BRIEFING_PERIODS",
    "build_briefing",
    "render_briefing_text",
    "save_briefing",
    "load_briefings",
]

BRIEFING_PERIODS = ("daily", "weekly")

# digest() row cap: enough for a quiet personal archive; larger periods are
# flagged with messages.truncated instead of silently miscounting.
_DIGEST_LIMIT = 500
# upcoming_tasks() horizon: any daily/weekly window (max 7 days) fits, and
# overdue tasks have no lower age bound, so this catches every case.
_TASK_HORIZON_DAYS = 365
_TOP_CHATS = 12
_TOP_SENDERS = 8
_TASK_LIST_CAP = 10
_PREVIEW_CHARS = 90

MEDIA_KINDS = ("image", "video", "audio", "document", "sticker")

# Turkish calendar names (stdlib strftime would need a tr_TR locale).
_TR_MONTHS = (
    "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
)
_TR_WEEKDAYS = (
    "Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar",
)


# --------------------------------------------------------------------------
# Small formatting helpers (pure)
# --------------------------------------------------------------------------


def _tr_date(d: date) -> str:
    """``2026-12-31`` -> ``"31 Aralık 2026 Perşembe"``."""
    return (
        f"{d.day} {_TR_MONTHS[d.month - 1]} {d.year} {_TR_WEEKDAYS[d.weekday()]}"
    )


def _tr_short(dt: datetime) -> str:
    """Compact ``31.12.2026 14:03`` for timeline-style lines."""
    return dt.strftime("%d.%m.%Y %H:%M")


def _preview(text: str | None, width: int = _PREVIEW_CHARS) -> str:
    body = " ".join(str(text or "").split())
    if len(body) <= width:
        return body
    return body[: width - 1].rstrip() + "…"


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _tz_name(tz) -> str:
    return str(getattr(tz, "key", None) or tz)


# --------------------------------------------------------------------------
# Period / range resolution
# --------------------------------------------------------------------------


def _anchor_date(value, zone) -> date:
    """Validate the ``date`` argument (None = today in ``zone``)."""
    if value is None:
        return datetime.now(zone).date()
    if isinstance(value, datetime):
        return _as_utc(value).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"invalid briefing date {value!r}: expected YYYY-MM-DD"
        ) from exc


def _period_bounds(period: str, anchor: date) -> tuple[date, date, int]:
    """Local first/last calendar day of the period (inclusive) and its length."""
    if period == "daily":
        return anchor, anchor, 1
    monday = anchor - timedelta(days=anchor.weekday())  # ISO week: Mon..Sun
    return monday, monday + timedelta(days=6), 7


# --------------------------------------------------------------------------
# Aggregation helpers (pure)
# --------------------------------------------------------------------------


def _sender_display(row: dict) -> str:
    """Sender name, or a log-safe masked jid when the name is missing."""
    name = row.get("sender_name")
    if name:
        return str(name)
    return mask_jid(row.get("sender_jid"))


def _local_dt(value: str | None, zone):
    dt = parse_iso(value)
    return dt.astimezone(zone) if dt else None


def _aggregate_messages(rows: list[dict], zone) -> tuple[list[dict], list[dict], dict]:
    """Per-chat and per-sender breakdowns + media counts from digest rows."""
    chats: dict[int, dict] = {}
    senders: dict[str, dict] = {}
    media: dict[str, int] = {}
    for r in rows:
        cid = int(r.get("chat_id") or 0)
        chat = chats.setdefault(cid, {
            "chat_id": cid,
            "chat": str(r.get("chat_name") or r.get("chat_jid") or cid),
            "chat_jid": r.get("chat_jid"),
            "chat_kind": r.get("chat_kind"),
            "count": 0,
            "first_at": None,
            "last_at": None,
            "senders": set(),
        })
        chat["count"] += 1
        first = _local_dt(r.get("sent_at"), zone)
        if first and (chat["first_at"] is None or first < chat["first_at"]):
            chat["first_at"] = first
        if first and (chat["last_at"] is None or first > chat["last_at"]):
            chat["last_at"] = first
        chat["senders"].add(_sender_display(r))

        sender = _sender_display(r)
        entry = senders.setdefault(sender, {"sender": sender, "count": 0})
        entry["count"] += 1

        kind = str(r.get("kind") or "other")
        if kind == "reaction":
            continue
        if r.get("media_sha256") or kind in MEDIA_KINDS:
            key = kind if kind in MEDIA_KINDS else "other"
            media[key] = media.get(key, 0) + 1

    chat_list = sorted(
        chats.values(),
        key=lambda c: (-c["count"], str(c["chat"]), c["chat_id"]),
    )
    for c in chat_list:
        c["first_at_local"] = _tr_short(c.pop("first_at")) if c["first_at"] else None
        c["last_at_local"] = _tr_short(c.pop("last_at")) if c["last_at"] else None
        c["senders"] = sorted(c.pop("senders"))
    sender_list = sorted(
        senders.values(), key=lambda s: (-s["count"], s["sender"])
    )
    media["total"] = sum(v for k, v in media.items() if k != "total")
    return chat_list, sender_list, media


def _compact_task(task: dict) -> dict:
    return {
        "id": task.get("id"),
        "title": task.get("title"),
        "due_date": task.get("due_date"),
        "due_local": task.get("due_local"),
        "status": task.get("status", "pending"),
        "chat": task.get("source_chat_name"),
        "overdue": bool(task.get("overdue")),
    }


def _build_task_section(service, utc_from: datetime, utc_to: datetime,
                        local_start: date,
                        local_end: date, stats: dict | None = None) -> dict:
    """Tasks due/overdue/new within the period + sidecar health."""
    # list_tasks reports the sidecar health ("built") and gives us the rows
    # for the "new tasks" list in the same read.
    try:
        listing = service.list_tasks(status=None, limit=1000)
    except Exception:  # noqa: BLE001 - a broken sidecar must not kill the briefing
        listing = {"built": False, "tasks": []}
    built = bool(listing.get("built"))
    all_tasks = listing.get("tasks") or []
    section: dict = {
        "built": built,
        "stats": stats or {},
        "due": [],
        "overdue": [],
        "new": [],
        "due_count": 0,
        "overdue_count": 0,
        "new_count": 0,
        "undated_count": 0,
    }
    upcoming: list[dict] = []
    if built:
        try:
            upcoming = service.upcoming_tasks(
                days=_TASK_HORIZON_DAYS, include_overdue=True, include_undated=True,
            ).get("tasks") or []
        except Exception:  # noqa: BLE001 - keep the briefing alive
            upcoming = []
    start_iso, end_iso = local_start.isoformat(), local_end.isoformat()
    undated = 0
    for t in upcoming:
        due_date = str(t.get("due_date") or "").strip()
        if not due_date:
            if t.get("status", "pending") == "pending":
                undated += 1
            continue
        if start_iso <= due_date <= end_iso:
            section["due"].append(_compact_task(t))
        elif due_date < start_iso and t.get("overdue"):
            section["overdue"].append(_compact_task(t))
    section["due_count"] = len(section["due"])
    section["overdue_count"] = len(section["overdue"])
    section["undated_count"] = undated
    # New tasks: created (any status) inside the period (UTC bounds).
    for t in all_tasks:
        created = parse_iso(t.get("created_at"))
        if created and utc_from <= _as_utc(created) <= utc_to:
            section["new"].append(_compact_task(t))
    section["new_count"] = len(section["new"])
    for key in ("due", "overdue", "new"):
        section[key] = section[key][:_TASK_LIST_CAP]
    return section


def _build_warnings(stats: dict, messages: dict, media_total: int,
                    tasks_built: bool | None = None) -> list[str]:
    """Turkish freshness/health warnings (deterministic, template-only)."""
    warnings: list[str] = []
    extraction = stats.get("extraction") or {}
    if media_total and not extraction.get("built"):
        warnings.append(
            "Dönemde medya var ama OCR/metin çıkarılmamış; "
            "'python -m wparchive extract' ile çıkarım yapın."
        )
    elif extraction.get("error"):
        warnings.append(
            f"{extraction['error']} medyanın metin çıkarımı hatalı; "
            "'wparchive extract --retry-errors' ile yeniden deneyin."
        )
    semantic = stats.get("semantic") or {}
    if semantic.get("enabled"):
        if not semantic.get("built"):
            warnings.append(
                "Semantik indeks yok; anlamsal arama kapalı. "
                "'wparchive semantic-index' ile oluşturun."
            )
        elif semantic.get("stale_config"):
            warnings.append(
                "Semantik indeks yapılandırması değişmiş; yeniden oluşturun."
            )
    tasks = stats.get("tasks") or {}
    # task_stats() itself carries no "built" key; the service fallback (missing
    # sidecar) does, and the briefing section derives it from list_tasks.
    built = tasks_built if tasks_built is not None else tasks.get("built", True)
    if not built:
        warnings.append(
            "Görev veritabanı bulunamadı; görev özeti atlandı. "
            "'wparchive tasks extract' ile oluşturun."
        )
    elif tasks.get("overdue"):
        warnings.append(f"{tasks['overdue']} görev gecikmiş durumda.")
    if messages.get("truncated"):
        warnings.append(
            f"Dönem {messages['total']} mesaj içeriyor; ilk "
            f"{messages['returned']} tanesi özetlendi (sohbet dökümü eksik olabilir)."
        )
    return warnings


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def build_briefing(service, period: str = "daily", *,
                   date=None, timezone: str | None = None) -> dict:
    """Build a Turkish daily/weekly briefing dict (pure; no writes, no LLM).

    Args:
        service: :class:`~wparchive.service.ArchiveService` (read-only use).
        period: ``"daily"`` (one local calendar day) or ``"weekly"``
            (the ISO week, Monday–Sunday, containing the anchor date).
        date: anchor ``YYYY-MM-DD`` (str/date); default: today in ``timezone``.
        timezone: IANA name overriding the configured archive timezone.

    Raises ``ValueError`` (``ArchiveValueError``-compatible codes via callers)
    for an unknown period or an unparsable date.  Handles empty archives and
    missing sidecars gracefully (zero counts + Turkish warnings).
    """
    period = str(period or "").strip().lower()
    if period not in BRIEFING_PERIODS:
        raise ValueError(
            f"invalid briefing period {period!r}: expected one of "
            f"{', '.join(BRIEFING_PERIODS)}"
        )
    zone = resolve_tz(timezone) if timezone else service.tz
    anchor = _anchor_date(date, zone)
    first_day, last_day, days = _period_bounds(period, anchor)

    start_local = datetime.combine(first_day, time.min, tzinfo=zone)
    end_local = datetime.combine(
        last_day, time(23, 59, 59, 999999), tzinfo=zone
    )
    utc_from, utc_to = _as_utc(start_local), _as_utc(end_local)

    digest = service.digest(
        since=utc_from.isoformat(), until=utc_to.isoformat(),
        limit=_DIGEST_LIMIT,
    )
    rows = digest.get("messages") or []
    chat_list, sender_list, media = _aggregate_messages(rows, zone)
    deleted = sum(1 for r in rows if r.get("is_deleted"))

    messages_section = {
        "total": int(digest.get("total") or 0),
        "returned": len(rows),
        "truncated": bool(digest.get("truncated")),
        "deleted": deleted,
        "chats_active": len(chat_list),
        "senders_active": len(sender_list),
    }

    stats = service.stats()
    tasks_section = _build_task_section(
        service, utc_from, utc_to, first_day, last_day, stats.get("tasks")
    )
    if period == "daily":
        label = _tr_date(first_day)
    else:
        label = (
            f"{first_day.day} {_TR_MONTHS[first_day.month - 1]} {first_day.year} – "
            f"{_tr_date(last_day)}"
        )
    briefing = {
        "kind": "briefing",
        "period": period,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "timezone": _tz_name(zone),
        "date": anchor.isoformat(),
        "range": {
            "date_from": utc_from.isoformat(),
            "date_to": utc_to.isoformat(),
            "local_from": start_local.isoformat(),
            "local_to": end_local.isoformat(),
            "local_date_from": first_day.isoformat(),
            "local_date_to": last_day.isoformat(),
            "days": days,
            "label": label,
        },
        "messages": messages_section,
        "chats": chat_list[:_TOP_CHATS],
        "senders": sender_list[:_TOP_SENDERS],
        "media": media,
        "tasks": tasks_section,
        "archive": {
            "messages": stats.get("messages"),
            "chats": stats.get("chats"),
            "media": (stats.get("media") or {}).get("count"),
        },
        "semantic": {
            key: stats.get("semantic", {}).get(key)
            for key in ("enabled", "built", "indexed_messages", "indexed_at")
        },
        "extraction": {
            key: stats.get("extraction", {}).get(key)
            for key in ("built", "count", "ok", "error", "skipped", "updated_at")
        },
        "warnings": [],
    }
    briefing["warnings"] = _build_warnings(
        stats, messages_section, media.get("total", 0),
        tasks_built=tasks_section["built"],
    )
    return briefing


def render_briefing_text(data: dict) -> str:
    """Render a briefing dict as a compact Turkish plain-text report.

    Pure formatting over the dict from :func:`build_briefing`; tolerates
    missing keys so older payloads still render.
    """
    period = str(data.get("period") or "daily")
    heading = "GÜNLÜK BRIEFING" if period == "daily" else "HAFTALIK BRIEFING"
    rng = data.get("range") or {}
    tz_name = data.get("timezone") or ""
    lines: list[str] = [f"{heading} — {rng.get('label') or data.get('date') or '?'}"]
    if rng.get("local_from") and rng.get("local_to"):
        loc_from = parse_iso(rng["local_from"])
        loc_to = parse_iso(rng["local_to"])
        if loc_from and loc_to:
            lines.append(
                f"Dönem: {_tr_short(loc_from)} – {_tr_short(loc_to)} ({tz_name})"
            )

    msgs = data.get("messages") or {}
    if not msgs.get("total"):
        lines.append("")
        lines.append("Bu dönemde yeni mesaj yok.")
    else:
        lines.append("")
        extra = f", {msgs['deleted']} silinmiş" if msgs.get("deleted") else ""
        lines.append(
            f"Mesajlar: {msgs['total']} mesaj, {msgs.get('chats_active', 0)} sohbet, "
            f"{msgs.get('senders_active', 0)} gönderen{extra}"
        )
        chats = data.get("chats") or []
        if chats:
            lines.append("Sohbetler:")
            for c in chats:
                last = f" (son {c['last_at_local']})" if c.get("last_at_local") else ""
                lines.append(f"  • {c.get('chat') or c.get('chat_id')} — "
                             f"{c.get('count', 0)} mesaj{last}")
        senders = data.get("senders") or []
        if senders:
            names = ", ".join(
                f"{s['sender']} ({s['count']})" for s in senders[:5]
            )
            lines.append(f"Gönderenler: {names}")
        media = data.get("media") or {}
        if media.get("total"):
            parts = [
                f"{kind} {media[kind]}"
                for kind in ("image", "video", "audio", "document", "sticker")
                if media.get(kind)
            ]
            detail = f" ({', '.join(parts)})" if parts else ""
            lines.append(f"Medya: {media['total']}{detail}")

    tasks = data.get("tasks") or {}
    if tasks:
        lines.append("")
        if not tasks.get("built", False):
            lines.append("Görevler: veritabanı yok (özet atlandı)")
        else:
            bits = [f"{tasks.get('due_count', 0)} dönemde teslim"]
            if tasks.get("overdue_count"):
                bits.append(f"{tasks['overdue_count']} gecikmiş")
            if tasks.get("new_count"):
                bits.append(f"{tasks.get('new_count')} yeni")
            if tasks.get("undated_count"):
                bits.append(f"{tasks.get('undated_count')} tarihsiz")
            lines.append("Görevler: " + ", ".join(bits))
            for key, title in (("due", "Teslim"), ("overdue", "Gecikmiş"),
                               ("new", "Yeni")):
                for t in tasks.get(key) or []:
                    when = t.get("due_date") or "tarihsiz"
                    chat = f" @{t['chat']}" if t.get("chat") else ""
                    mark = "!gecikti " if (key == "overdue" or t.get("overdue")) else ""
                    lines.append(f"  • {mark}{t.get('title') or '?'} "
                                 f"(bitiş {when}{chat})")

    warnings = data.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("Uyarılar:")
        for w in warnings:
            lines.append(f"  • {w}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Optional sidecar persistence (briefings.sqlite only; main DB stays read-only)
# --------------------------------------------------------------------------

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS briefings(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        period TEXT NOT NULL,
        anchor_date TEXT NOT NULL,
        timezone TEXT,
        generated_at TEXT,
        date_from TEXT,
        date_to TEXT,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(period, anchor_date)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_briefings_period ON briefings(period, anchor_date)",
)


def _briefing_db_path(service) -> Path:
    return Path(service.cfg.storage.root) / "briefings" / "briefings.sqlite"


def _open_rw(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    if not existed:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    for stmt in _SCHEMA:
        conn.execute(stmt)
    return conn


def save_briefing(service, data: dict) -> dict:
    """Persist one briefing payload in the sidecar (upsert per period+date).

    The sidecar lives at ``<storage root>/briefings/briefings.sqlite``; the
    main archive DB is never written.  Re-saving the same period/anchor date
    replaces the stored payload.
    """
    period = str(data.get("period") or "daily")
    anchor = str(data.get("date") or "")
    if not anchor:
        raise ValueError("briefing payload is missing the 'date' anchor")
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    rng = data.get("range") or {}
    payload = json.dumps(data, ensure_ascii=False)
    path = _briefing_db_path(service)
    conn = _open_rw(path)
    try:
        cur = conn.execute(
            """
            INSERT INTO briefings(
                period, anchor_date, timezone, generated_at,
                date_from, date_to, payload, updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(period, anchor_date) DO UPDATE SET
                timezone = excluded.timezone,
                generated_at = excluded.generated_at,
                date_from = excluded.date_from,
                date_to = excluded.date_to,
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (
                period, anchor, data.get("timezone"),
                data.get("generated_at"), rng.get("date_from"),
                rng.get("date_to"), payload, now_iso,
            ),
        )
        row = conn.execute(
            "SELECT id FROM briefings WHERE period = ? AND anchor_date = ?",
            (period, anchor),
        ).fetchone()
    finally:
        conn.close()
    return {
        "path": str(path),
        "id": int(row["id"]) if row else (cur.lastrowid or 0),
        "period": period,
        "anchor_date": anchor,
        "updated": True,
    }


def load_briefings(service, *, period: str | None = None,
                   limit: int = 30) -> list[dict]:
    """Read stored briefings (newest anchor first) from the sidecar.

    Missing sidecar -> empty list.  Each item carries the stored columns plus
    the parsed payload under ``"briefing"``.
    """
    path = _briefing_db_path(service)
    if not path.is_file():
        return []
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM briefings"
        params: list = []
        if period:
            sql += " WHERE period = ?"
            params.append(str(period))
        sql += " ORDER BY anchor_date DESC, id DESC LIMIT ?"
        params.append(max(1, min(365, int(limit))))
        out = []
        for row in conn.execute(sql, params):
            item = dict(row)
            try:
                item["briefing"] = json.loads(item.pop("payload"))
            except (TypeError, ValueError):
                item["briefing"] = None
            out.append(item)
        return out
    finally:
        conn.close()
