"""export.py tests: nightly Markdown dumps."""

import re
from datetime import date

from wparchive import normalize as nz
from wparchive.export import export_day


def test_export_day_with_deleted_and_media(store, cfg):
    store.store_message(nz.normalize_message({
        "msg_id": "e1", "chat_jid": "120363@g.us", "chat_name": "Bahçe Ekibi",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00", "kind": "text", "text": "domates ekildi",
    }))
    store.store_message(nz.normalize_message({
        "msg_id": "e2", "chat_jid": "120363@g.us", "chat_name": "Bahçe Ekibi",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:05:00+00:00", "kind": "text", "text": "gizli not",
    }))
    d = nz.normalize_deletion({"msg_id": "e2", "chat_jid": "120363@g.us",
                               "deleted_at": "2026-12-14T10:07:00+00:00"})
    assert store.apply_deletion(d) == "deleted"

    store.store_message(nz.normalize_message({
        "msg_id": "e3", "chat_jid": "120363@g.us", "chat_name": "Bahçe Ekibi",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ayşe",
        "sent_at": "2026-12-14T10:10:00+00:00", "kind": "image", "caption": "sera foto",
    }))
    sha = "c" * 64
    store.upsert_media({"sha256": sha, "path": str(cfg.storage.media_dir / "cc" / f"{sha}.webp"),
                        "mime": "image/webp", "orig_size": 100, "stored_size": 80, "compressed": 1})
    store.set_media_sha256(1, "e3", sha)

    files = export_day(store, cfg, date(2026, 12, 14))
    assert len(files) == 1
    out = files[0].read_text(encoding="utf-8")
    assert files[0].parent == cfg.storage.export_dir / "bahce-ekibi"
    assert files[0].name == "2026-12-14.md"

    assert "Ali: domates ekildi" in out
    assert re.search(r"^- \[\d\d:\d\d\] Ali: domates ekildi$", out, re.M)
    assert "gizli not **[SİLİNDİ" in out                      # original + tag
    assert f"../../media/cc/{sha}.webp" in out  # relative link
    assert "sera foto" in out


def test_export_no_rows_is_empty(store, cfg):
    assert export_day(store, cfg, date(2001, 1, 1)) == []


def test_export_slug_collision(store, cfg):
    for i, jid in enumerate(("1203630001@g.us", "1203630002@g.us")):
        store.store_message(nz.normalize_message({
            "msg_id": f"x{i}", "chat_jid": jid, "chat_name": "Aynı İsim",
            "sent_at": "2026-12-14T10:00:00+00:00", "kind": "text", "text": f"m{i}",
        }))
    files = export_day(store, cfg, date(2026, 12, 14))
    assert len(files) == 2
    assert files[0].parent != files[1].parent
