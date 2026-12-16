"""namesync.py: read the neonize session store READ-ONLY and fill the archive DB."""
import sqlite3
from pathlib import Path

import pytest

from wparchive import normalize as nz
from wparchive.namesync import sync_names


def _make_session(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE whatsmeow_contacts(
        our_jid TEXT, their_jid TEXT, first_name TEXT, full_name TEXT,
        push_name TEXT, business_name TEXT, redacted_phone TEXT,
        PRIMARY KEY(our_jid, their_jid))""")
    conn.execute("""CREATE TABLE whatsmeow_lid_map(lid TEXT PRIMARY KEY, pn TEXT UNIQUE NOT NULL)""")
    conn.executemany(
        "INSERT INTO whatsmeow_contacts VALUES(?,?,?,?,?,?,?)",
        [
            ("me", "905111111111@s.whatsapp.net", "", "Ayşe Yılmaz", "Ayşe", "", ""),
            ("me", "905222222222@s.whatsapp.net", "", "", "Mehmet", "", ""),
            ("me", "905333333333@s.whatsapp.net", "", "İş", "", "", ""),
            ("me", "1@bot", "", "Copilot", "", "", ""),
        ],
    )
    conn.execute("INSERT INTO whatsmeow_lid_map VALUES(?,?)", ("111222333", "905111111111"))
    conn.commit()
    conn.close()


def test_sync_names_pn_and_lid(tmp_path: Path, store, cfg):
    session_path = tmp_path / "session.db"
    _make_session(session_path)
    # PN-addressed DM: no name
    store.store_message(nz.normalize_message({
        "msg_id": "a1", "chat_jid": "905111111111@s.whatsapp.net",
        "sender_jid": "905111111111@s.whatsapp.net",
        "sent_at": "2026-12-14T10:00:00+00:00", "kind": "text", "text": "selam",
    }))
    # LID-addressed DM: same human via LID
    store.store_message(nz.normalize_message({
        "msg_id": "a2", "chat_jid": "111222333@lid",
        "sender_jid": "111222333@lid",
        "sent_at": "2026-12-14T10:01:00+00:00", "kind": "text", "text": "naber",
    }))
    # no push name at all in session -> push missing
    store.store_message(nz.normalize_message({
        "msg_id": "a3", "chat_jid": "905333333333@s.whatsapp.net",
        "sender_jid": "905333333333@s.whatsapp.net",
        "sent_at": "2026-12-14T10:02:00+00:00", "kind": "text", "text": "is",
    }))

    stats = sync_names(store, session_path)
    assert stats["session_found"] == 5  # 4 contacts (incl. bot) + LID key
    rows = {r["msg_id"]: r for r in store.chat_messages(1, 1, 10)}
    assert rows["a1"]["sender_name"] == "Ayşe Yılmaz"
    # LID messages get the same saved name through the lid_map
    lid_chat_id = None
    for ch in store.list_chats():
        if ch["jid"] == "111222333@lid":
            lid_chat_id = ch["id"]
    assert lid_chat_id is not None
    lid_rows = store.chat_messages(lid_chat_id, 1, 10)
    assert lid_rows[0]["sender_name"] == "Ayşe Yılmaz"
    # chat names filled for DMs from session names
    chat_map = {c["jid"]: c["name"] for c in store.list_chats()}
    assert chat_map["905111111111@s.whatsapp.net"] == "Ayşe Yılmaz"
    assert chat_map["111222333@lid"] == "Ayşe Yılmaz"
    assert chat_map["905333333333@s.whatsapp.net"] == "İş"

    # idempotency: second run does not re-fill or duplicate
    stats2 = sync_names(store, session_path)
    assert stats2["senders_filled"] == 0
    assert stats2["chats_filled"] == 0


def test_sync_names_missing_session(tmp_path: Path, store):
    stats = sync_names(store, tmp_path / "nope.db")
    assert stats["skipped"] == 1
    assert stats["contacts_updated"] == 0


def test_sync_names_writes_only_archive(tmp_path: Path, store):
    """Session DB must remain untouched (checked by mtime/size)."""
    session_path = tmp_path / "session.db"
    _make_session(session_path)
    before = (session_path.stat().st_size, session_path.stat().st_mtime_ns)
    sync_names(store, session_path)
    after = (session_path.stat().st_size, session_path.stat().st_mtime_ns)
    assert before == after
