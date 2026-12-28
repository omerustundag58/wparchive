from __future__ import annotations

import time
from types import SimpleNamespace

from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message, ProtocolMessage
from neonize.proto.waHistorySync.WAWebProtobufsHistorySync_pb2 import HistorySync
from neonize.proto.waWeb.WAWebProtobufsWeb_pb2 import WebMessageInfo

from wparchive.client import ArchiveClient


def _text(chat: str, msg_id: str, text: str, ts: int, sender: str = "15551234567@s.whatsapp.net"):
    w = WebMessageInfo()
    w.key.remoteJID = chat
    w.key.ID = msg_id
    w.key.fromMe = False
    w.key.participant = sender
    w.message.conversation = text
    w.messageTimestamp = ts
    w.pushName = "Ali"
    w.status = 1
    return w


def _image(chat: str, msg_id: str, ts: int):
    w = WebMessageInfo()
    w.key.remoteJID = chat
    w.key.ID = msg_id
    w.key.fromMe = False
    w.key.participant = "15551234567@s.whatsapp.net"
    img = w.message.imageMessage
    img.mimetype = "image/jpeg"
    img.caption = "foto"
    w.messageTimestamp = ts
    w.pushName = "Ali"
    w.status = 1
    return w


def _revoke(chat: str, msg_id: str, target: str, ts: int,
            actor: str = "15551234567@s.whatsapp.net"):
    w = WebMessageInfo()
    w.key.remoteJID = chat
    w.key.ID = msg_id
    w.key.fromMe = False
    w.key.participant = actor
    pm = w.message.protocolMessage
    pm.type = ProtocolMessage.REVOKE
    pm.key.remoteJID = chat
    pm.key.ID = target
    w.messageTimestamp = ts
    w.status = 1
    return w


def _history(chat: str, items: list[WebMessageInfo], name: str = "Grup") -> SimpleNamespace:
    hs = HistorySync()
    conv = hs.conversations.add()
    conv.ID = chat
    conv.name = name
    for w in items:
        conv.messages.add().message.CopyFrom(w)
    return SimpleNamespace(Data=hs)


def test_flush_stores_before_media_and_revoke_preserves_order(cfg, store):
    cfg.media.skip_history_media = False
    client = ArchiveClient(cfg, store)
    client.self_jid = "1000@s.whatsapp.net"
    calls = []

    original_store = store.store_messages

    def spy_store(messages):
        ids = original_store(messages)
        calls.append(("store", [m.msg_id for m in messages], ids))
        return ids

    store.store_messages = spy_store
    client.media.submit = lambda chat_id, msg_id, *a, **kw: (
        calls.append(("media", msg_id, kw)) or True
    )
    original_delete = store.apply_deletion

    def spy_delete(deletion):
        outcome = original_delete(deletion)
        calls.append(("revoke", deletion.msg_id, outcome))
        return outcome

    store.apply_deletion = spy_delete

    chat = "1203630001@g.us"
    now = int(time.time())
    ev = _history(chat, [
        _text(chat, "m1", "birinci", now - 30),
        _image(chat, "m2", now - 20),
        _revoke(chat, "r1", "m1", now - 10),
        _text(chat, "m3", "ucuncu", now),
    ])
    try:
        client._on_history(None, ev)
    finally:
        client.media.close()

    kinds = [c[0] for c in calls]
    assert kinds == ["store", "media", "revoke", "store"]
    assert calls[0][1] == ["m1", "m2"]
    assert calls[1][1] == "m2"
    assert calls[1][2]["is_history"] is True
    assert calls[2][1:] == ("m1", "deleted")
    assert calls[3][1] == ["m3"]

    row = store.get_message_row(1, "m1")
    assert row["text"] == "birinci" and row["is_deleted"] == 1
    assert store.count_messages() == 3


def test_history_batches_in_chunks_of_200(cfg, store, monkeypatch):
    client = ArchiveClient(cfg, store)
    client.self_jid = "1000@s.whatsapp.net"
    client.media.submit = lambda *a, **kw: True
    batch_sizes = []
    original_store = store.store_messages

    def spy_store(messages):
        batch_sizes.append(len(messages))
        return original_store(messages)

    monkeypatch.setattr(store, "store_messages", spy_store)
    chat = "1203630002@g.us"
    now = int(time.time())
    items = [_text(chat, f"m{i}", f"mesaj {i}", now - 300 + i) for i in range(205)]
    try:
        client._on_history(None, _history(chat, items))
    finally:
        client.media.close()
    assert batch_sizes == [200, 5]
    assert store.count_messages() == 205


def test_history_media_not_queued_when_row_store_fails(cfg, store, monkeypatch):
    client = ArchiveClient(cfg, store)
    client.self_jid = "1000@s.whatsapp.net"
    queued = []
    client.media.submit = lambda chat_id, msg_id, *a, **kw: queued.append(msg_id) or True
    monkeypatch.setattr(store, "store_messages", lambda messages: [0, 77][:len(messages)])
    chat = "1203630003@g.us"
    now = int(time.time())
    ev = _history(chat, [_image(chat, "bad", now - 5), _image(chat, "good", now)])
    try:
        client._on_history(None, ev)
    finally:
        client.media.close()
    assert queued == ["good"]
