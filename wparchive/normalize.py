"""Event normalization: raw event dicts -> typed records for the store.

`client.py` converts neonize protobuf events into plain dicts; this module is
library-independent so unit tests can feed fake events without importing
neonize.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from typing import Any

log = logging.getLogger("wparchive.normalize")

# Message kinds stored in messages.kind
KINDS = {
    "text",
    "image",
    "video",
    "audio",
    "sticker",
    "document",
    "location",
    "contact",
    "reaction",
    "poll",
    "system",
    "revocation",
    "other",
}

CHAT_JID_RE = re.compile(r"^[^@\s]+@[^@\s]+$")


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def iso_from_epoch(seconds: int | float | None) -> str:
    if not seconds:
        return utcnow_iso()
    v = int(seconds)
    try:
        return datetime.fromtimestamp(v, tz=UTC).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        pass
    # Out of range as seconds: the value very likely carries a finer unit
    # (millisecond timestamps appear on some WhatsApp delivery paths —
    # e.g. messages fetched via the unavailable-message/add-on path).
    for div, unit in ((1000, "ms"), (1_000_000, "us"), (1_000_000_000, "ns")):
        try:
            out = datetime.fromtimestamp(v // div, tz=UTC).isoformat(timespec="seconds")
        except (ValueError, OSError, OverflowError):
            continue
        log.info("iso_from_epoch: assumed %s unit for %d -> %s", unit, v, out)
        return out
    log.warning("iso_from_epoch: unusable timestamp %r; using now", seconds)
    return utcnow_iso()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


def mask_jid(jid: str | None) -> str:
    """Return a log-safe jid: hides most of the phone number."""
    if not jid:
        return "<none>"
    try:
        user, server = jid.split("@", 1)
    except ValueError:
        return jid[:2] + "***"
    if len(user) <= 4:
        shown = "*" * len(user)
    else:
        shown = user[:2] + "*" * (len(user) - 4) + user[-2:]
    return f"{shown}@{server}"


def chat_kind_for_jid(jid: str) -> str:
    """Classify a chat by its jid ('group' | 'dm' | 'status' | 'other')."""
    if jid.endswith("@g.us"):
        return "group"
    if jid == "status@broadcast":
        return "status"
    if jid.endswith("@broadcast") or jid.endswith("@newsletter"):
        return "channel"
    if "@" in jid:
        return "dm"
    return "other"


def slugify(name: str | None, fallback: str) -> str:
    """Filesystem-safe slug for export directories."""
    if name:
        text = unicodedata.normalize("NFKD", name)
        text = text.encode("ascii", "ignore").decode("ascii")
        text = re.sub(r"[^a-zA-Z0-9-]+", "-", text).strip("-_").lower()
        text = re.sub(r"-{2,}", "-", text).strip("-")
        if text:
            return text[:60]
    return fallback


@dataclass
class MediaRef:
    """Declared media metadata (from the event; download happens later)."""

    mime: str | None = None
    filename: str | None = None
    declared_size: int | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None


@dataclass
class NormalizedMessage:
    msg_id: str
    chat_jid: str
    sent_at: str
    received_at: str
    kind: str = "other"
    chat_name: str | None = None
    sender_jid: str | None = None
    sender_name: str | None = None
    text: str | None = None
    caption: str | None = None
    media: MediaRef | None = None
    quoted_msg_id: str | None = None
    is_history: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def chat_kind(self) -> str:
        return chat_kind_for_jid(self.chat_jid)


@dataclass
class NormalizedDeletion:
    """A 'deleted for everyone' revocation targeting another message."""

    msg_id: str
    chat_jid: str
    deleted_by: str | None
    deleted_at: str
    raw: dict[str, Any] = field(default_factory=dict)


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_message(raw: dict[str, Any]) -> NormalizedMessage | None:
    """Validate + normalize a raw message dict (see client.py for producers)."""
    msg_id = _clean_text(raw.get("msg_id"))
    chat_jid = _clean_text(raw.get("chat_jid"))
    if not msg_id or not chat_jid or not CHAT_JID_RE.match(chat_jid):
        return None

    received_at = raw.get("received_at") or utcnow_iso()
    sent_at = raw.get("sent_at") or received_at
    if not parse_iso(sent_at):
        sent_at = received_at if parse_iso(received_at) else utcnow_iso()

    kind = _clean_text(raw.get("kind")) or "other"
    if kind not in KINDS:
        kind = "other"

    media = None
    if isinstance(raw.get("media"), dict):
        m = raw["media"]
        media = MediaRef(
            mime=_clean_text(m.get("mime")),
            filename=_clean_text(m.get("filename")),
            declared_size=int(m["declared_size"]) if m.get("declared_size") else None,
            width=int(m["width"]) if m.get("width") else None,
            height=int(m["height"]) if m.get("height") else None,
            duration=float(m["duration"]) if m.get("duration") else None,
        )

    return NormalizedMessage(
        msg_id=msg_id,
        chat_jid=chat_jid,
        chat_name=_clean_text(raw.get("chat_name")),
        sender_jid=_clean_text(raw.get("sender_jid")),
        sender_name=_clean_text(raw.get("sender_name")),
        sent_at=sent_at,
        received_at=received_at,
        kind=kind,
        text=_clean_text(raw.get("text")),
        caption=_clean_text(raw.get("caption")),
        media=media,
        quoted_msg_id=_clean_text(raw.get("quoted_msg_id")),
        is_history=bool(raw.get("is_history", False)),
        raw=raw.get("raw") if isinstance(raw.get("raw"), dict) else dict(raw),
    )


def normalize_deletion(raw: dict[str, Any]) -> NormalizedDeletion | None:
    """Validate + normalize a revoke event dict."""
    msg_id = _clean_text(raw.get("msg_id"))
    chat_jid = _clean_text(raw.get("chat_jid"))
    if not msg_id or not chat_jid or not CHAT_JID_RE.match(chat_jid):
        return None
    return NormalizedDeletion(
        msg_id=msg_id,
        chat_jid=chat_jid,
        deleted_by=_clean_text(raw.get("deleted_by")),
        deleted_at=raw.get("deleted_at") or utcnow_iso(),
        raw=raw.get("raw") if isinstance(raw.get("raw"), dict) else dict(raw),
    )


def raw_json_of(obj: Any) -> str | None:
    """Serialize the raw event for the raw_json column (compact, safe)."""
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return None
