"""Nightly Markdown dumps: export/<chat-slug>/<YYYY-MM-DD>.md

Line format: `[HH:MM] Sender: text` and, for deleted messages, the original
text followed by `[SİLİNDİ HH:MM]`. Media links are relative to the export
file (../../media/...).
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .config import Config
from .normalize import parse_iso, slugify
from .store import Store

log = logging.getLogger("wparchive.export")


def _local(dt_iso: str, day: date) -> datetime | None:
    """Convert a stored UTC iso timestamp to local time (None if other day)."""
    dt = parse_iso(dt_iso)
    if dt is None:
        return None
    local = dt.astimezone()
    if local.date() != day:
        return None
    return local


def day_bounds(day: date) -> tuple[str, str]:
    """Local-day boundaries expressed as UTC ISO strings."""
    start_local = datetime(day.year, day.month, day.day).astimezone()
    end_local = start_local + timedelta(days=1)
    return (
        start_local.astimezone(UTC).isoformat(timespec="seconds"),
        (end_local - timedelta(seconds=1)).astimezone(UTC).isoformat(timespec="seconds"),
    )


def _media_markdown(row, storage) -> str:
    media_path = row["media_path"] if "media_path" in row.keys() else None
    if not media_path:
        return ""
    resolved = storage.resolve_media_path(media_path)
    try:
        rel = resolved.relative_to(storage.root)
    except ValueError:
        rel = Path("media", resolved.parent.name, resolved.name)
    name = resolved.name
    return f"[📎 {name}](../../{rel.as_posix()})"


def export_day(store: Store, cfg: Config, day: date) -> list[Path]:
    """Write one Markdown file per chat for *day*. Returns written paths."""
    start, end = day_bounds(day)
    rows = store.messages_between(start, end)
    if not rows:
        return []

    by_chat: dict[int, list] = {}
    meta: dict[int, tuple[str, str | None]] = {}
    for row in rows:
        by_chat.setdefault(row["chat_id"], []).append(row)
        if row["chat_id"] not in meta:
            chat_name = row["chat_name"]
            slug = slugify(chat_name, f"chat-{row['chat_id']}")
            meta[row["chat_id"]] = (slug, chat_name)

    # avoid slug collisions between different chats
    used: dict[str, int] = {}
    slug_for: dict[int, str] = {}
    for chat_id, (slug, _name) in meta.items():
        if slug in used and used[slug] != chat_id:
            slug = f"{slug}-{chat_id}"
            slug_for[chat_id] = slug
        used[slug_for.get(chat_id, slug)] = chat_id
    for chat_id, (slug, _name) in meta.items():
        slug_for.setdefault(chat_id, slug)

    written: list[Path] = []
    day_str = day.isoformat()
    for chat_id, chat_rows in by_chat.items():
        slug, chat_name = meta[chat_id]
        chat_dir = cfg.storage.export_dir / slug_for[chat_id]
        chat_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out_path = chat_dir / f"{day_str}.md"
        lines = [f"# {chat_name or chat_rows[0]['chat_jid']} — {day_str}", ""]
        for row in chat_rows:
            local = _local(row["sent_at"], day)
            hh_mm = local.strftime("%H:%M") if local else "--:--"
            sender = row["sender_name"] or row["sender_jid"] or "?"
            body = row["text"] or row["caption"] or ""
            link = _media_markdown(row, cfg.storage)
            if row["kind"] == "image":
                body = body or "📷 foto"
            elif row["kind"] in ("video", "audio", "document", "sticker") and not body:
                body = f"📎 {row['kind']}"
            elif not body:
                body = f"_{row['kind']}_"
            if link:
                body = f"{body} {link}".strip()
            line = f"- [{hh_mm}] {sender}: {body}"
            if row["is_deleted"]:
                deleted_local = _local(row["deleted_at"], day)
                del_hh = deleted_local.strftime("%H:%M") if deleted_local else "--:--"
                line += f" **[SİLİNDİ {del_hh}]**"
            lines.append(line)
        tmp = out_path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(out_path)
        written.append(out_path)
    log.info("export: %d file(s) for %s", len(written), day_str)
    return written


def export_recent(store: Store, cfg: Config, days: int = 2) -> list[Path]:
    """Export the last *days* days (used nightly: yesterday + today)."""
    written: list[Path] = []
    today = datetime.now(UTC).astimezone().date()
    for offset in range(days - 1, -1, -1):
        written.extend(export_day(store, cfg, today - timedelta(days=offset)))
    return written
