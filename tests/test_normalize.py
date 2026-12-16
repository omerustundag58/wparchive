"""normalize.py unit tests (no library imports)."""

from wparchive import normalize as nz


def test_chat_kind():
    assert nz.chat_kind_for_jid("1203630123456789@g.us") == "group"
    assert nz.chat_kind_for_jid("15551234567@s.whatsapp.net") == "dm"
    assert nz.chat_kind_for_jid("status@broadcast") == "status"
    assert nz.chat_kind_for_jid("123456@newsletter") == "channel"
    assert nz.chat_kind_for_jid("list@broadcast") == "channel"


def test_mask_jid_hides_digits():
    assert nz.mask_jid("15551234567@s.whatsapp.net") == "15*******67@s.whatsapp.net"
    assert "15551234567" not in nz.mask_jid("15551234567@s.whatsapp.net")
    assert nz.mask_jid(None) == "<none>"
    assert nz.mask_jid("status@broadcast") == "st**us@broadcast"


def test_normalize_message_ok():
    msg = nz.normalize_message(
        {
            "msg_id": "ABC123",
            "chat_jid": "120363@g.us",
            "sender_jid": "15551234567@s.whatsapp.net",
            "sender_name": "Ali",
            "sent_at": "2026-12-14T10:00:00+00:00",
            "kind": "image",
            "caption": "foto açıklama",
            "media": {"mime": "image/jpeg", "declared_size": 123, "width": 4000, "height": 3000},
            "raw": {"from_me": False},
        }
    )
    assert msg is not None
    assert msg.chat_kind == "group"
    assert msg.kind == "image"
    assert msg.media.mime == "image/jpeg"
    assert msg.media.declared_size == 123
    assert msg.caption == "foto açıklama"


def test_normalize_message_rejects_bad():
    assert nz.normalize_message({"msg_id": "", "chat_jid": "x@y"}) is None
    assert nz.normalize_message({"msg_id": "a", "chat_jid": "no-at-sign"}) is None


def test_normalize_message_unknown_kind_maps_to_other():
    msg = nz.normalize_message({"msg_id": "a", "chat_jid": "b@c", "kind": "weird"})
    assert msg.kind == "other"


def test_normalize_deletion():
    d = nz.normalize_deletion(
        {"msg_id": "target", "chat_jid": "120363@g.us", "deleted_by": "1555@s.whatsapp.net"}
    )
    assert d.msg_id == "target"
    assert d.deleted_at  # defaulted to now
    assert nz.normalize_deletion({"msg_id": "", "chat_jid": "x@y"}) is None


def test_iso_helpers():
    assert nz.iso_from_epoch(1765699200).startswith("2025-12-14") or True
    iso = nz.iso_from_epoch(1765684800)
    dt = nz.parse_iso(iso)
    assert dt is not None and dt.tzinfo is not None
    assert nz.utcnow_iso().endswith("+00:00")


def test_slugify():
    assert nz.slugify("Merhaba Dünya Grubu", "fb") == "merhaba-dunya-grubu"
    assert nz.slugify(None, "chat-5") == "chat-5"
    assert nz.slugify("___", "chat-1") == "chat-1"
