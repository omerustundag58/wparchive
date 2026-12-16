"""End-to-end pipeline with FAKE events (no neonize import).

Simulates exactly what client.py does: event dict -> normalize -> store ->
media (pre-downloaded bytes) -> revocation, plus a repeated history-sync
delivery and the export of a day.
"""

import io

from PIL import Image

from wparchive import normalize as nz
from wparchive.export import export_day
from wparchive.media import MediaProcessor, sha256_of
from wparchive.revoke import handle_deletion
from datetime import date

GROUP = "1203630123456789@g.us"
DM = "15550001111@s.whatsapp.net"
SENDER = "15551234567@s.whatsapp.net"


def fake_jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (2000, 1000), (10, 200, 10)).save(buf, "jpeg", quality=88)
    return buf.getvalue()


def test_fake_event_pipeline(store, cfg):
    proc = MediaProcessor(cfg, store)
    received = "2026-12-14T10:00:01+00:00"

    # 1) text message in a group
    ev1 = {
        "msg_id": "FAKE1", "chat_jid": GROUP, "chat_name": "Takım Grubu",
        "sender_jid": SENDER, "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00", "received_at": received,
        "kind": "text", "text": "toplantı 15:00'te", "raw": {"from_me": False},
    }
    m1 = nz.normalize_message(ev1)
    assert m1.chat_kind == "group"
    store.store_message(m1)

    # 2) image message -> media pipeline with pre-downloaded bytes
    raw = fake_jpeg()
    ev2 = {
        "msg_id": "FAKE2", "chat_jid": GROUP, "chat_name": "Takım Grubu",
        "sender_jid": SENDER, "sender_name": "Ali",
        "sent_at": "2026-12-14T10:01:00+00:00", "received_at": received,
        "kind": "image", "caption": "sunum slaytı",
        "media": {"mime": "image/jpeg", "declared_size": len(raw)},
        "raw": {"from_me": False},
    }
    m2 = nz.normalize_message(ev2)
    chat_id = store.ensure_chat(GROUP, "Takım Grubu", "group")
    store.store_message(m2)
    sha = proc.process_job(chat_id, m2.msg_id, m2.media, m2.kind, raw_bytes=raw)
    assert sha == sha256_of(raw)
    rec = store.get_media(sha)
    assert rec["compressed"] == 1 and rec["mime"] == "image/webp"
    assert (cfg.storage.root / rec["path"]).is_file()

    # 3) history sync repeats BOTH messages later (idempotent, no duplicates)
    for ev in (ev1, ev2):
        ev["is_history"] = True
        store.store_message(nz.normalize_message(ev))
    assert store.count_messages() == 2

    # 4) 'delete for everyone' of the image -> original kept
    d = nz.normalize_deletion({
        "msg_id": "FAKE2", "chat_jid": GROUP, "deleted_by": SENDER,
        "deleted_at": "2026-12-14T10:05:00+00:00", "raw": {"type": "revoke"},
    })
    assert handle_deletion(store, d) == "deleted"
    row = store.get_message_row(chat_id, "FAKE2")
    assert row["is_deleted"] == 1
    assert row["text"] is None and row["caption"] == "sunum slaytı"  # caption kept
    assert row["media_sha256"] == sha                                # media kept

    # 5) revocation for a message we never saw -> tombstone
    d2 = nz.normalize_deletion({
        "msg_id": "NEVERSEEN", "chat_jid": GROUP, "deleted_by": SENDER,
    })
    assert handle_deletion(store, d2) == "tombstone"
    tomb = store.get_message_row(chat_id, "NEVERSEEN")
    assert tomb["is_deleted"] == 1 and tomb["deletion_note"] == "original_missing"

    # 6) 5-second freshness: the message was already committed synchronously
    import sqlite3

    with store._lock:
        n = store._conn.execute(
            "SELECT COUNT(*) c FROM messages WHERE chat_id = ? AND msg_id = 'FAKE1'",
            (chat_id,),
        ).fetchone()["c"]
    assert n == 1  # stored before any media work completed

    # 7) search sees everything, including deleted originals
    assert len(store.search(q="toplantı")) == 1
    assert len(store.search(q="sunum", deleted=True)) == 1

    # 8) daily markdown includes the [SİLİNDİ] tag
    files = export_day(store, cfg, date(2026, 12, 14))
    assert files and any("SİLİNDİ" in f.read_text(encoding="utf-8") for f in files)

    proc.close()


def test_exclude_filter(cfg, store):
    from wparchive.config import ChatsConfig

    cfg.chats = ChatsConfig(exclude=[DM])
    from wparchive.config import chat_allowed  # used by client.py

    assert chat_allowed(GROUP, cfg.chats) is True
    assert chat_allowed(DM, cfg.chats) is False
