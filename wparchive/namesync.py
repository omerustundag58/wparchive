"""Sync contact/chat display names from the neonize session store into the archive DB.

Reads the neonize SQLite session database (whatsmeow_contacts, whatsmeow_lid_map)
READ-ONLY and writes display names into the archive DB:
- contacts table: phone + saved_name (full_name, falling back to first_name) + push_name
- messages: sender_name backfilled from push/saved name when missing
- chats: DM chats (and other LID-addressed chats) get a display name when empty

Never writes to the session DB. Names are user-private data: file permissions
stay 600/700 and logs only carry counts.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from .normalize import utcnow_iso

log = logging.getLogger("wparchive.namesync")


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        f"file:{path}?mode=ro", uri=True, timeout=10
    )
    conn.row_factory = sqlite3.Row
    return conn


def _lid_to_pn(session: sqlite3.Connection) -> dict[str, str]:
    mapping: dict[str, str] = {}
    try:
        rows = session.execute("SELECT lid, pn FROM whatsmeow_lid_map").fetchall()
    except sqlite3.OperationalError:
        return mapping
    for r in rows:
        lid = str(r["lid"] or "").strip()
        pn = str(r["pn"] or "").strip()
        if lid and pn:
            mapping[lid] = pn if "@" in pn else f"{pn}@s.whatsapp.net"
    return mapping


def _load_session(session_path: Path) -> dict[str, dict]:
    """Return {jid_or_lid: {saved_name, push_name, business_name}} merged contacts."""
    merged: dict[str, dict] = {}

    def _add(key: str, info: dict) -> None:
        key = key.strip().lower()
        cur = merged.get(key)
        if cur:
            for k, v in info.items():
                cur[k] = cur[k] or v
        else:
            merged[key] = dict(info)

    raw: list[dict] = []
    with _open_ro(session_path) as session:
        try:
            contacts = session.execute(
                "SELECT their_jid, first_name, full_name, push_name, business_name "
                "FROM whatsmeow_contacts"
            ).fetchall()
        except sqlite3.OperationalError:
            log.warning("session contacts table missing/unreadable; name sync skipped")
            return merged
        lid_map = _lid_to_pn(session)

    for c in contacts:
        jid = str(c["their_jid"] or "").strip()
        if not jid:
            continue
        saved = (c["full_name"] or "").strip() or (c["first_name"] or "").strip()
        raw.append(
            {
                "their_jid": jid,
                "saved_name": saved or None,
                "push_name": (c["push_name"] or "").strip() or None,
                "business_name": (c["business_name"] or "").strip() or None,
            }
        )

    for entry in raw:
        jid = entry["their_jid"]
        info = {
            "saved_name": entry["saved_name"],
            "push_name": entry["push_name"],
            "business_name": entry["business_name"],
        }
        _add(jid, info)
        # map LID form to the PN form if the session knows the pair
        local = jid.split("@", 1)[0]
        pn = lid_map.get(local) or lid_map.get(jid)
        if pn:
            _add(pn, info)

    # WhatsApp re-addresses DMs between PN and LID forms; expose both keys.
    extra: dict[str, dict] = {}
    for key, info in merged.items():
        local, _, server = key.partition("@")
        if server == "s.whatsapp.net" and local.isdigit():
            for lid, pn in lid_map.items():
                pn_local = pn.split("@", 1)[0]
                if pn_local == local:
                    extra[f"{lid}@lid"] = info
                    break
    for key, info in extra.items():
        _add(key, info)

    return merged


def sync_names(store, session_path: str | Path | None) -> dict:
    """Populate contacts/messages/chats with names from the session DB.

    Returns a small stats dict (counts only — never jids or names)."""
    stats = {"session_found": 0, "contacts_updated": 0,
             "senders_filled": 0, "chats_filled": 0, "skipped": 0}
    path = Path(session_path) if session_path else None
    if not path or not path.is_file():
        log.warning("session DB not found; name sync skipped")
        stats["skipped"] = 1
        return stats

    session = _load_session(path)
    stats["session_found"] = len(session)
    if not session:
        return stats

    with store._tx() as conn:  # single transaction: all-or-nothing name update
        for jid, info in session.items():
            saved = info.get("saved_name") or info.get("business_name")
            push = info.get("push_name")
            phone = jid.split("@", 1)[0] if jid.endswith("@s.whatsapp.net") else None
            if not (saved or push):
                continue
            conn.execute(
                """INSERT INTO contacts(jid, phone, saved_name, push_name, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(jid) DO UPDATE SET
                     phone = COALESCE(excluded.phone, contacts.phone),
                     saved_name = COALESCE(excluded.saved_name, contacts.saved_name),
                     push_name = COALESCE(excluded.push_name, contacts.push_name),
                     updated_at = excluded.updated_at""",
                (jid, phone, saved, push, utcnow_iso()),
            )
            stats["contacts_updated"] += 1

        # backfill sender_name on rows that have none, using the session names
        cur = conn.execute(
            """SELECT DISTINCT sender_jid FROM messages
               WHERE sender_jid IS NOT NULL AND sender_jid != ''"""
        )
        for row in cur.fetchall():
            jid = row["sender_jid"] if isinstance(row, sqlite3.Row) else row[0]
            info = session.get(jid) or session.get(jid.lower())
            if not info:
                continue
            name = info.get("saved_name") or info.get("business_name") or info.get("push_name")
            if not name:
                continue
            res = conn.execute(
                "UPDATE messages SET sender_name = ? WHERE sender_jid = ? AND sender_name IS NULL",
                (name, jid),
            )
            stats["senders_filled"] += res.rowcount

        # fill the archive chats table for DMs (chats named by session)
        cur = conn.execute(
            "SELECT id, jid FROM chats WHERE name IS NULL OR name = ''"
        )
        for row in cur.fetchall():
            rowid = row["id"] if isinstance(row, sqlite3.Row) else row[0]
            jid = row["jid"] if isinstance(row, sqlite3.Row) else row[1]
            info = session.get(jid) or session.get(jid.lower())
            if not info:
                continue
            name = info.get("saved_name") or info.get("business_name") or info.get("push_name")
            if name:
                conn.execute("UPDATE chats SET name = ? WHERE id = ?", (name, rowid))
                stats["chats_filled"] += 1

    log.info(
        "name sync: session_contacts=%d contacts_written=%d senders_filled=%d chats_filled=%d",
        stats["session_found"], stats["contacts_updated"],
        stats["senders_filled"], stats["chats_filled"],
    )
    return stats
