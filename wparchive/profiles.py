"""Extractive person/chat/topic profiles & timelines (no LLM).

Every function here is deterministic extraction over the existing read-only
service queries (:meth:`~wparchive.service.ArchiveService.search`,
``list_senders``, ``list_chats``, ``resolve_chat``): counts, breakdowns and
chronological event lists.  No embeddings, no network, no model calls.

Name matching uses the archive's Turkish-aware fold
(:func:`wparchive.service.turkish_fold`), so "ALİ", "ali" and "Ali" match the
same person.  Ambiguous or missing senders/chats raise
:class:`~wparchive.service.ArchiveLookupError` with a machine-readable code
(``ambiguous_sender`` / ``sender_not_found`` / ``ambiguous_chat`` /
``chat_not_found``) and a fix hint listing the candidates.

Nothing in this module writes anywhere: main DB, media directory and sidecars
are only ever read.
"""

from __future__ import annotations

from .normalize import mask_jid, parse_iso
from .service import (
    MAX_PAGE_SIZE,
    ArchiveLookupError,
    ArchiveValueError,
    resolve_tz,
    to_local_iso,
    turkish_fold,
)

__all__ = [
    "person_profile",
    "chat_profile",
    "topic_timeline",
    "render_profile_text",
]

# Timeline cap: one full search page (the service clamps page sizes anyway).
_MAX_TIMELINE = MAX_PAGE_SIZE
# Widest relevance pool fetched for a topic timeline (3 search pages).
_TOPIC_POOL = 3 * MAX_PAGE_SIZE
# chat_profile: participants/media counts are aggregated over this many of
# the most recent messages (exact totals are reported separately).
_CHAT_WINDOW_DEFAULT = 500
# chat_profile: per-chat exact counts are computed for at most this many chats.
_PERSON_MAX_CHATS = 100
_PREVIEW_CHARS = 140

# Sender-name match levels (same ordering philosophy as service._chat_matches).
_SCORE_JID = 950
_SCORE_EXACT_NAME = 900
_SCORE_NAME_PREFIX = 800
_SCORE_NAME_TOKENS = 700
_SCORE_NAME_SUBSTRING = 600
_SCORE_JID_SUBSTRING = 400


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def _preview(text: str | None, width: int = _PREVIEW_CHARS) -> str:
    body = " ".join(str(text or "").split())
    if len(body) <= width:
        return body
    return body[: width - 1].rstrip() + "…"


def _sender_display(row: dict) -> str:
    name = row.get("sender_name") or row.get("sender")
    if name:
        return str(name)
    return mask_jid(row.get("sender_jid"))


def _match_senders(senders: list[dict], query: str) -> list[dict]:
    """Ranked fuzzy sender matches (Turkish-aware fold; pure).

    Scoring (higher is better): exact jid, exact name, name prefix, all query
    tokens in the name, name substring, jid substring.  Ties keep the
    chattier sender first.
    """
    q = turkish_fold(query).strip()
    if not q:
        return []
    tokens = [t for t in q.split() if t]
    scored: list[dict] = []
    for s in senders:
        name = str(s.get("sender_name") or "")
        jid = str(s.get("sender_jid") or "")
        fname, fjid = turkish_fold(name), turkish_fold(jid)
        score, how = 0, None
        if jid and q == fjid:
            score, how = _SCORE_JID, "jid"
        elif name and q == fname:
            score, how = _SCORE_EXACT_NAME, "exact_name"
        elif name and fname.startswith(q):
            score, how = _SCORE_NAME_PREFIX, "name_prefix"
        elif name and tokens and all(t in fname for t in tokens):
            score, how = _SCORE_NAME_TOKENS, "name_tokens"
        elif name and q in fname:
            score, how = _SCORE_NAME_SUBSTRING, "name_substring"
        elif jid and q in fjid:
            score, how = _SCORE_JID_SUBSTRING, "jid_substring"
        if score:
            scored.append({
                "jid": jid,
                "name": name or None,
                "n_messages": int(s.get("n_messages") or 0),
                "score": score,
                "matched_by": how,
            })
    scored.sort(
        key=lambda m: (m["score"], m["n_messages"], m["jid"] or ""),
        reverse=True,
    )
    return scored


def _check_ambiguous(matches: list[dict], query: str, what: str) -> None:
    """Raise when the top two candidates tie (deterministic disambiguation)."""
    if len(matches) > 1 and matches[1]["score"] == matches[0]["score"]:
        labels = ", ".join(
            f"{m.get('name') or m.get('jid') or m.get('display_name')}"
            f" ({m.get('jid') or m.get('id')})"
            for m in matches[:5]
        )
        raise ArchiveLookupError(
            f"{what} query {query!r} is ambiguous: {labels}",
            code=f"ambiguous_{what}",
            fix=(
                f"repeat with the exact {'jid' if what == 'sender' else 'chat id or jid'} "
                "of the intended candidate"
            ),
        )


def _event(row: dict, zone, topic: bool = False) -> dict:
    """One timeline event from a compact/full message row."""
    text = row.get("text") or row.get("caption") or ""
    event = {
        "id": row.get("id"),
        "msg_id": row.get("msg_id"),
        "chat_id": row.get("chat_id"),
        "chat": str(
            row.get("chat_name") or row.get("chat_jid")
            or row.get("chat_id") or "?"
        ),
        "sender": _sender_display(row),
        "sent_at": row.get("sent_at"),
        "sent_at_local": to_local_iso(row.get("sent_at"), zone),
        "kind": row.get("kind"),
        "chat_kind": row.get("chat_kind"),
        "media": bool(row.get("media_sha256")),
        "media_mime": row.get("media_mime"),
        "is_deleted": bool(row.get("is_deleted")),
        "preview": _preview(text),
    }
    if topic and row.get("snippet"):
        event["snippet"] = _preview(row.get("snippet"))
    return event


def _activity_bounds(service, zone, filters: dict) -> tuple[str | None, str | None]:
    """(newest, oldest) local timestamps for a search filter set (exact)."""
    res = service.search(**filters, page=1, page_size=1)
    total = int(res.get("total") or 0)
    if not total or not res.get("results"):
        return None, None
    newest = res["results"][0]
    page_size = MAX_PAGE_SIZE
    last_page = (total + page_size - 1) // page_size
    oldest_row = None
    if last_page > 1:
        tail = service.search(**filters, page=last_page, page_size=page_size)
        oldest_row = (tail.get("results") or [None])[-1]
    else:
        # page 1 already covers everything when read with a full page
        full = service.search(**filters, page=1, page_size=page_size)
        oldest_row = (full.get("results") or [None])[-1]
    return (
        to_local_iso(newest.get("sent_at"), zone),
        to_local_iso(oldest_row.get("sent_at"), zone) if oldest_row else None,
    )


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def person_profile(service, sender_query: str, *, limit: int = 50,
                   timezone: str | None = None,
                   max_chats: int = _PERSON_MAX_CHATS) -> dict:
    """Extractive profile + timeline for one person (read-only, no LLM).

    ``sender_query`` is matched fuzzily against
    :meth:`~wparchive.service.ArchiveService.list_senders` with the
    Turkish-aware fold; an empty query raises ``empty_query``, no match
    raises ``sender_not_found`` and a tie between candidates raises
    ``ambiguous_sender`` (all with fix hints listing the candidates).

    ``limit`` caps the timeline (at most :data:`MAX_PAGE_SIZE` most recent
    messages, rendered chronologically); ``max_chats`` bounds how many chats
    get exact per-chat counts.
    """
    query = str(sender_query or "").strip()
    if not query:
        raise ArchiveValueError(
            "sender query must not be empty",
            code="empty_query",
            fix="pass a person's name (or part of it) or a jid; "
                "use wparchive_list_senders for all senders",
        )
    zone = resolve_tz(timezone) if timezone else service.tz
    senders = service.list_senders(limit=1000).get("senders") or []
    matches = _match_senders(senders, query)
    if not matches:
        raise ArchiveLookupError(
            f"no archived sender matches {query!r}; use wparchive_list_senders "
            "to browse known sender names and jids, then retry with the exact "
            "name or jid",
            code="sender_not_found",
            fix="use wparchive_list_senders to browse known sender names/jids, "
                "then retry with the exact name or jid",
        )
    _check_ambiguous(matches, query, "sender")
    best = matches[0]
    jid = best["jid"]
    tl_limit = max(1, min(int(limit), _MAX_TIMELINE))

    total = int(service.search(sender=jid, page=1, page_size=1)["total"])
    media_total = int(
        service.search(sender=jid, has_media=True, page=1, page_size=1)["total"]
    )
    deleted_total = int(
        service.search(sender=jid, deleted=True, page=1, page_size=1)["total"]
    )
    chats: list[dict] = []
    for chat in (service.list_chats().get("chats") or [])[: max(1, int(max_chats))]:
        try:
            n = int(service.search(
                sender=jid, chat=int(chat["id"]), page=1, page_size=1,
            )["total"])
        except (KeyError, TypeError, ValueError):
            continue
        if n:
            chats.append({
                "chat_id": int(chat["id"]),
                "chat": str(chat["name"] or chat["jid"] or chat["id"]),
                "chat_jid": chat["jid"],
                "kind": chat["kind"],
                "count": n,
            })
    chats.sort(key=lambda c: (-c["count"], c["chat"]))

    page = service.search(sender=jid, page=1, page_size=tl_limit)
    events = [_event(r, zone) for r in reversed(page.get("results") or [])]
    newest_local, oldest_local = _activity_bounds(service, zone, {"sender": jid})

    return {
        "kind": "person",
        "query": query,
        "sender": {
            "jid": jid,
            "name": best["name"],
            "messages_total": best["n_messages"],
            "match_score": best["score"],
            "matched_by": best["matched_by"],
            "verified": best["matched_by"] in ("jid", "exact_name"),
        },
        "stats": {
            "messages": total,
            "media": media_total,
            "deleted": deleted_total,
            "chats": len(chats),
            "first_activity": oldest_local,
            "last_activity": newest_local,
            "timeline_events": len(events),
        },
        "chats": chats,
        "timeline": events,
        "candidates": [
            {k: m[k] for k in ("jid", "name", "score", "matched_by")}
            for m in matches[:5]
        ],
    }


def chat_profile(service, chat_query: str, *, limit: int = 50,
                 timezone: str | None = None,
                 window: int = _CHAT_WINDOW_DEFAULT) -> dict:
    """Extractive profile + timeline for one chat (read-only, no LLM).

    ``chat_query`` resolves via :meth:`~wparchive.service.ArchiveService.
    resolve_chat` (fuzzy name/jid/id).  Missing chats raise
    ``chat_not_found``; ties between candidates raise ``ambiguous_chat``.
    Exact totals (messages/media/deleted) always cover the whole chat;
    participant counts are aggregated over the ``window`` most recent
    messages and reported as such.
    """
    query = str(chat_query or "").strip()
    if not query:
        raise ArchiveValueError(
            "chat query must not be empty",
            code="empty_query",
            fix="pass a chat name, jid or numeric id; "
                "use wparchive_list_chats for the full list",
        )
    zone = resolve_tz(timezone) if timezone else service.tz
    resolved = service.resolve_chat(query)
    matches = resolved.get("matches") or []
    if not matches:  # defensive: resolve_chat raises chat_not_found itself
        raise ArchiveLookupError(
            f"no archived chat matches {query!r}",
            code="chat_not_found",
            fix="use wparchive_list_chats to browse all chats",
        )
    _check_ambiguous(matches, query, "chat")
    best = matches[0]
    chat_id = int(best["id"])
    tl_limit = max(1, min(int(limit), _MAX_TIMELINE))
    win = max(1, min(int(window), 2000))

    filters = {"chat": chat_id}
    total = int(service.search(**filters, page=1, page_size=1)["total"])
    media_total = int(
        service.search(**filters, has_media=True, page=1, page_size=1)["total"]
    )
    deleted_total = int(
        service.search(**filters, deleted=True, page=1, page_size=1)["total"]
    )

    # Recent window: newest-first pages until ``win`` rows (or chat end).
    newest_rows: list[dict] = []
    page = 1
    while len(newest_rows) < win:
        res = service.search(**filters, page=page, page_size=MAX_PAGE_SIZE)
        rows = res.get("results") or []
        if not rows:
            break
        newest_rows.extend(rows)
        if len(rows) < MAX_PAGE_SIZE:
            break
        page += 1
    newest_rows = newest_rows[:win]

    participants_map: dict[str, dict] = {}
    for r in newest_rows:
        name = _sender_display(r)
        entry = participants_map.setdefault(
            name, {"sender": name, "count": 0, "media": 0},
        )
        entry["count"] += 1
        if r.get("media_sha256"):
            entry["media"] += 1
    participants = sorted(
        participants_map.values(), key=lambda p: (-p["count"], p["sender"]),
    )

    events = [_event(r, zone) for r in reversed(newest_rows[:tl_limit])]
    newest_local, oldest_local = _activity_bounds(service, zone, filters)

    return {
        "kind": "chat",
        "query": query,
        "chat": {
            "id": chat_id,
            "name": best.get("name"),
            "display_name": best.get("display_name") or best.get("name"),
            "jid": best.get("jid"),
            "kind": best.get("kind"),
        },
        "stats": {
            "messages": total,
            "media": media_total,
            "deleted": deleted_total,
            "participants": len(participants),
            "window_messages": len(newest_rows),
            "first_activity": oldest_local,
            "last_activity": newest_local,
            "timeline_events": len(events),
        },
        "participants": participants[:_MAX_TIMELINE],
        "timeline": events,
        "alternatives": [
            {"id": m.get("id"), "name": m.get("name"), "jid": m.get("jid")}
            for m in matches[1:5]
        ],
    }


def topic_timeline(service, keywords, *, limit: int = 50,
                   timezone: str | None = None,
                   chat: str | int | None = None) -> dict:
    """Chronological timeline of messages matching topic keywords (no LLM).

    ``keywords`` is a string ("sınav tarihi") or a list of words; tokens are
    AND-combined by the full-text search (duplicates are dropped, order does
    not matter).  ``chat`` optionally narrows the topic to one chat id or
    exact jid.  Up to ``_TOPIC_POOL`` matches are fetched (most relevant
    first), merged, sorted chronologically and the ``limit`` most recent ones
    are returned; ``stats`` reports whether the pool covered every match
    (``pool_covered``) or the topic was truncated.  Each event carries the
    usual timeline fields plus a ``snippet``.
    """
    if isinstance(keywords, (list, tuple, set)):
        query = " ".join(sorted({str(k).strip() for k in keywords if str(k).strip()}))
    else:
        query = " ".join(str(keywords or "").split())
    if not query:
        raise ArchiveValueError(
            "topic keywords must not be empty",
            code="empty_query",
            fix="pass one or more words to follow over time, e.g. 'sınav tarih'",
        )
    zone = resolve_tz(timezone) if timezone else service.tz
    tl_limit = max(1, min(int(limit), _MAX_TIMELINE))

    rows_by_id: dict[int, dict] = {}
    total = 0
    page = 1
    while len(rows_by_id) < _TOPIC_POOL:
        res = service.search(
            q=query, chat=chat, page=page, page_size=MAX_PAGE_SIZE,
            include_reactions=False,
        )
        total = int(res.get("total") or 0)
        rows = res.get("results") or []
        if not rows:
            break
        for r in rows:
            rows_by_id.setdefault(int(r["id"]), r)
        if len(rows) < MAX_PAGE_SIZE or len(rows_by_id) >= total:
            break
        page += 1

    rows = sorted(
        rows_by_id.values(),
        key=lambda r: (str(r.get("sent_at") or ""), int(r.get("id") or 0)),
    )
    pool_covered = total <= len(rows)
    if len(rows) > tl_limit:
        rows = rows[-tl_limit:]  # most recent within the pool
    return {
        "kind": "topic",
        "query": query,
        "chat": chat,
        "stats": {
            "total": total,
            "events": len(rows),
            "truncated": total > len(rows),
            "pool_covered": pool_covered,
        },
        "timeline": [_event(r, zone, topic=True) for r in rows],
    }


# --------------------------------------------------------------------------
# Turkish text rendering (pure formatting)
# --------------------------------------------------------------------------


def _parse_local(value: str | None) -> str:
    """``2026-12-31T14:03:00+03:00`` -> ``"31.12.2026 14:03"`` (keeps offset)."""
    if not value:
        return "?"
    dt = parse_iso(value)
    if dt is None:
        return str(value)
    return dt.strftime("%d.%m.%Y %H:%M")


def _render_events(events: list[dict], with_chat: bool = True) -> list[str]:
    lines: list[str] = []
    for e in events:
        when_s = _parse_local(e.get("sent_at_local"))
        where = f" · {e.get('chat')}" if with_chat and e.get("chat") else ""
        sender = e.get("sender") or "?"
        body = e.get("snippet") or e.get("preview") or ""
        flag = "[silindi] " if e.get("is_deleted") else ""
        media = " [medya]" if e.get("media") else ""
        head = f"  • {when_s}{where} · {sender}:"
        if body or flag.strip() or media.strip():
            lines.append(f"{head} {flag}{body}{media}".rstrip())
        else:
            lines.append(head.rstrip(":"))
    return lines


def render_profile_text(data: dict) -> str:
    """Render a profile/timeline dict as Turkish plain text (pure).

    Accepts the dicts returned by :func:`person_profile`,
    :func:`chat_profile` and :func:`topic_timeline`; missing keys render as
    placeholders instead of raising.
    """
    kind = str(data.get("kind") or "")
    lines: list[str] = []
    if kind == "person":
        sender = data.get("sender") or {}
        title = sender.get("name") or sender.get("jid") or data.get("query") or "?"
        lines.append(f"KİŞİ PROFİLİ: {title}")
        if sender.get("jid"):
            lines.append(f"jid: {sender['jid']}")
            if not sender.get("verified"):
                lines.append("(not: ad eşleşmesi yaklaşık; kişi doğrulanmadı)")
        stats = data.get("stats") or {}
        lines.append("")
        lines.append(
            f"Toplam {stats.get('messages', 0)} mesaj, "
            f"{stats.get('chats', 0)} sohbette, {stats.get('media', 0)} medya"
            + (f", {stats['deleted']} silinmiş" if stats.get("deleted") else "")
        )
        if stats.get("first_activity") or stats.get("last_activity"):
            lines.append(
                f"İlk mesaj: {_parse_local(stats.get('first_activity'))} · "
                f"Son mesaj: {_parse_local(stats.get('last_activity'))}"
            )
        chats = data.get("chats") or []
        if chats:
            lines.append("")
            lines.append("Sohbetler:")
            for c in chats:
                lines.append(f"  • {c.get('chat') or c.get('chat_id')} — "
                             f"{c.get('count', 0)} mesaj")
    elif kind == "chat":
        chat = data.get("chat") or {}
        title = (chat.get("display_name") or chat.get("name")
                 or chat.get("jid") or data.get("query") or "?")
        kind_tr = {"group": "grup", "dm": "bireysel"}.get(
            str(chat.get("kind") or ""), chat.get("kind") or ""
        )
        suffix = f" ({kind_tr})" if kind_tr else ""
        lines.append(f"SOHBET PROFİLİ: {title}{suffix}")
        if chat.get("jid"):
            lines.append(f"jid: {chat['jid']}")
        stats = data.get("stats") or {}
        lines.append("")
        lines.append(
            f"Toplam {stats.get('messages', 0)} mesaj, "
            f"{stats.get('media', 0)} medya"
            + (f", {stats['deleted']} silinmiş" if stats.get("deleted") else "")
        )
        if stats.get("window_messages"):
            lines.append(
                f"Katılımcılar (son {stats['window_messages']} mesaj): "
                f"{stats.get('participants', 0)} kişi"
            )
        if stats.get("first_activity") or stats.get("last_activity"):
            lines.append(
                f"İlk mesaj: {_parse_local(stats.get('first_activity'))} · "
                f"Son mesaj: {_parse_local(stats.get('last_activity'))}"
            )
        participants = data.get("participants") or []
        if participants:
            lines.append("")
            lines.append("Katılımcılar:")
            for p in participants:
                media = f" ({p['media']} medya)" if p.get("media") else ""
                lines.append(f"  • {p.get('sender') or '?'} — "
                             f"{p.get('count', 0)} mesaj{media}")
    elif kind == "topic":
        lines.append(f"KONU ZAMAN ÇİZELGESİ: \"{data.get('query') or '?'}\"")
        stats = data.get("stats") or {}
        total = stats.get("total", 0)
        if not total:
            lines.append("")
            lines.append("Eşleşen mesaj yok.")
            return "\n".join(lines)
        shown = stats.get("events", 0)
        tail = (
            f"Son {shown} tanesi gösteriliyor."
            if total > shown
            else "Tümü kronolojik sırada."
        )
        lines.append(f"Toplam {total} eşleşme. {tail}")
    else:
        lines.append(f"PROFİL: {data.get('query') or '?'}")

    events = data.get("timeline") or []
    if events:
        lines.append("")
        lines.append("Son mesajlar:" if kind != "topic" else "Zaman çizelgesi:")
        lines.extend(_render_events(events, with_chat=(kind != "chat")))
    elif kind in ("person", "chat"):
        lines.append("")
        lines.append("Zaman aralığında mesaj yok.")
    return "\n".join(lines)
