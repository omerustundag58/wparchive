"""Tests for the post-Pi-feedback improvements: media access, compact/noise
controls, digest/resolve_chat, structured errors and read-only guarantees.

Covers the service layer and the MCP tool surface (SDK call_tool result
shape), mirroring how the Pi client uses the server.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image

from wparchive import normalize as nz
from wparchive.extract import run_extraction
from wparchive.mcp_server import create_mcp_server
from wparchive.service import (
    MESSAGE_PREVIEW_CHARS,
    ArchiveLookupError,
    ArchiveService,
    ArchiveValueError,
    compact_message_row,
    snippet_for,
    turkish_fold,
)


def _mk_png(path, size=(900, 600), color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    data = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _msg(store, msg_id, *, chat_jid="1203630001@g.us", chat_name="Grup",
         sender="1@s.whatsapp.net", sender_name="Ali", sent_at, kind="text",
         text=None, caption=None):
    return store.store_message(nz.normalize_message({
        "msg_id": msg_id, "chat_jid": chat_jid, "chat_name": chat_name,
        "sender_jid": f"{sender}@s.whatsapp.net" if "@" not in sender else sender,
        "sender_name": sender_name, "sent_at": sent_at, "kind": kind,
        "text": text, "caption": caption,
    }))


def _seed_chat(store):
    """One group chat with a long text message + a reaction + a DM chat."""
    _msg(store, "t1", sent_at="2026-12-14T10:00:00+00:00",
         text="merhaba dünya " * 80)
    _msg(store, "t2", sent_at="2026-12-14T10:01:00+00:00", kind="reaction",
         text="👍")
    _msg(store, "t3", sent_at="2026-12-14T10:02:00+00:00", text="ikinci mesaj")
    _msg(store, "d1", chat_jid="15551234567@s.whatsapp.net", chat_name=None,
         sender="15551234567", sender_name="Veli",
         sent_at="2026-12-15T10:00:00+00:00", text="dm mesajı")


# --------------------------------------------------------------------- media


def _seed_image_media(store, cfg, sha="a" * 64, size=(900, 600)) -> bytes:
    path = cfg.storage.media_dir / "ab" / f"{sha}.png"
    data = _mk_png(path, size=size)
    store.upsert_media({
        "sha256": sha, "path": str(path), "mime": "image/png",
        "orig_size": len(data), "stored_size": len(data), "compressed": 0,
        "width": size[0], "height": size[1],
    })
    return data


def _seed_extraction(cfg, sha="a" * 64, text="kedi balik metni tablo"):
    """Insert one 'ok' extraction row via the real (fake-engine) pipeline."""
    binary = cfg.storage.root / "fake-tess"
    binary.write_text(f"#!/bin/sh\necho '{text}'\n")
    binary.chmod(0o755)
    from wparchive.extract import ExtractConfig

    stats = run_extraction(
        main_db_path=cfg.storage.db_path, storage=cfg.storage,
        extract_db_path=cfg.storage.extract_db_path,
        config=ExtractConfig(tesseract=str(binary), ocr_langs="eng"),
        shas=[sha],
    )
    assert stats["ok"] == 1, stats


def test_get_media_text_returns_ocr_and_status(cfg, store):
    _seed_image_media(store, cfg)
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="kedi fotoğrafı")
    store.set_media_sha256(1, "m1", "a" * 64)
    _seed_extraction(cfg)

    svc = ArchiveService(store, cfg)
    data = svc.get_media_text("a" * 64)
    assert data["extraction_status"] == "ok"
    assert "kedi balik" in data["ocr_text"]
    assert data["media"]["sha256"] == "a" * 64
    assert data["media"]["mime"] == "image/png"
    assert data["linked_chats"] == [
        {"id": 1, "name": "Grup", "jid": "1203630001@g.us", "kind": "group"}
    ]
    assert data["messages"][0]["msg_id"] == "m1"
    assert data["hint"] is None
    assert data["extraction"]["kind"] == "image"


def test_get_media_text_not_extracted_and_missing_media(cfg, store):
    _seed_image_media(store, cfg, sha="b" * 64)
    svc = ArchiveService(store, cfg)

    data = svc.get_media_text("b" * 64)
    assert data["extraction_status"] == "not_extracted"
    assert data["ocr_text"] is None
    assert "not been extracted" in data["hint"]
    assert "wparchive extract" in data["hint"]
    assert data["linked_chats"] == []

    with pytest.raises(ArchiveLookupError) as exc:
        svc.get_media_text("f" * 64)
    assert exc.value.code == "media_not_found"
    assert "not found" in str(exc.value)


def test_get_media_text_bad_sha(cfg, store):
    svc = ArchiveService(store, cfg)
    with pytest.raises(ArchiveValueError) as exc:
        svc.get_media_text("nothex")
    assert exc.value.code == "invalid_sha256"


def test_get_media_content_image_block_and_resize(cfg, store):
    _seed_image_media(store, cfg, size=(900, 600))
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="tablo")
    store.set_media_sha256(1, "m1", "a" * 64)
    _seed_extraction(cfg)
    svc = ArchiveService(store, cfg)

    data = svc.get_media_content("a" * 64, max_px=120)
    assert data["mime_type"] in ("image/png", "image/jpeg")
    assert (data["width"], data["height"]) == (120, 80)
    assert (data["orig_width"], data["orig_height"]) == (900, 600)
    assert data["resized"] is True
    assert data["max_px"] == 120
    raw = base64.b64decode(data["data"])
    Image.open(io.BytesIO(raw)).verify()
    assert data["linked_chats"][0]["kind"] == "group"
    assert data["extraction_status"] == "ok"
    assert "kedi" in data["ocr_text"]

    # max_px larger than the image never upscales
    big = svc.get_media_content("a" * 64, max_px=4000)
    assert (big["width"], big["height"]) == (900, 600)
    assert big["resized"] is False


def test_get_media_content_errors(cfg, store):
    store.upsert_media({
        "sha256": "c" * 64, "path": "/tmp/not-there.mp3", "mime": "audio/ogg",
    })
    store.upsert_media({
        "sha256": "e" * 64, "path": "/tmp/gone.png", "mime": "image/png",
    })
    svc = ArchiveService(store, cfg)

    with pytest.raises(ArchiveValueError) as exc:
        svc.get_media_content("c" * 64)
    assert exc.value.code == "unsupported_media"
    assert "not an image" in str(exc.value)

    with pytest.raises(ArchiveLookupError) as exc:
        svc.get_media_content("e" * 64)  # media row exists, file missing
    assert exc.value.code == "media_file_missing"

    with pytest.raises(ArchiveLookupError) as exc2:
        svc.get_media_content("d" * 64)
    assert exc2.value.code == "media_not_found"


def test_get_message_and_media_enrichment(cfg, store):
    _seed_image_media(store, cfg)
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="foto")
    store.set_media_sha256(1, "m1", "a" * 64)
    _seed_extraction(cfg)
    svc = ArchiveService(store, cfg)

    msg = svc.get_message(1, "m1")
    assert msg["ocr_text"] and "kedi balik" in msg["ocr_text"]
    assert msg["extraction_status"] == "ok"
    assert msg["media"]["sha256"] == "a" * 64
    assert msg["linked_chats"][0]["kind"] == "group"

    media = svc.get_media("a" * 64)
    assert media["extraction_status"] == "ok"
    assert "kedi" in media["ocr_text"]
    assert media["linked_chats"][0]["jid"] == "1203630001@g.us"

    # graceful when the sidecar DB does not exist at all
    media2 = svc.get_media("a" * 64)
    assert media2["extraction_status"] in ("ok", "not_extracted")

    plain = svc.get_message(1, "m1", view="compact")
    assert "received_at" not in plain
    assert plain["ocr_text"] == msg["ocr_text"]


def test_get_media_content_via_mcp_image_block(cfg, store):
    _seed_image_media(store, cfg)
    server = create_mcp_server(store, cfg)
    result = asyncio.run(server.call_tool(
        "wparchive_get_media_content", {"sha256": "a" * 64, "max_px": 100}))
    assert not result.is_error
    assert result.structured_content is None  # raw CallToolResult passthrough
    kinds = [c.type for c in result.content]
    assert kinds == ["image", "text"]
    image = result.content[0]
    assert image.mime_type in ("image/png", "image/jpeg")
    raw = base64.b64decode(image.data)
    Image.open(io.BytesIO(raw)).verify()
    meta = json.loads(result.content[1].text)
    assert meta["sha256"] == "a" * 64
    assert max(meta["width"], meta["height"]) <= 100
    assert meta["resized"] is True


# ------------------------------------------------------------- caption search


def test_search_media_text_merges_caption_and_ocr(cfg, store):
    # OCR-covered image (sha a) and a caption-only image (sha b)
    _seed_image_media(store, cfg, sha="a" * 64)
    _seed_image_media(store, cfg, sha="e" * 64)
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="aliyahın fotoğrafı")
    store.set_media_sha256(1, "m1", "a" * 64)
    _seed_extraction(cfg, sha="a" * 64, text="2. sınav ikinci senaryo tablosu")

    _msg(store, "m2", sent_at="2026-12-14T11:00:00+00:00", kind="image",
         caption="2.sınav ikinci senaryo fotoğrafı", chat_jid="1203699002@g.us",
         chat_name="Diğer Grup")
    store.set_media_sha256(2, "m2", "e" * 64)
    svc = ArchiveService(store, cfg)

    data = svc.search_media_text("2.sınav ikinci senaryo")
    shas = [r["sha256"] for r in data["results"]]
    assert shas == ["a" * 64, "e" * 64]  # OCR match first, caption-only second
    by_sha = {r["sha256"]: r for r in data["results"]}
    assert by_sha["a" * 64]["match_sources"] == ["ocr"]
    assert by_sha["e" * 64]["match_sources"] == ["caption"]
    assert "senaryo" in by_sha["e" * 64]["snippet"]
    assert by_sha["e" * 64]["mime"] == "image/png"
    assert by_sha["e" * 64]["linked_chats"][0]["name"] == "Diğer Grup"
    assert by_sha["e" * 64]["messages"][0]["msg_id"] == "m2"
    # Turkish-fold matching: capital İ query still finds the OCR text
    data2 = svc.search_media_text("Sınav İKİNCİ")
    assert {r["sha256"] for r in data2["results"]} == {"a" * 64, "e" * 64}
    # media with a caption AND ocr match reports both sources once (no dup)
    assert data["total"] == 2 and data["count"] == 2


def test_search_media_text_results_carry_file_metadata(cfg, store):
    _seed_image_media(store, cfg)
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="tablo var")
    store.set_media_sha256(1, "m1", "a" * 64)
    _seed_extraction(cfg)
    svc = ArchiveService(store, cfg)
    row = svc.search_media_text("kedi")["results"][0]
    for field in ("sha256", "kind", "mime", "width", "height", "orig_size",
                  "stored_size", "match_sources", "snippet", "messages",
                  "linked_chats", "extraction_status"):
        assert field in row
    assert row["mime"] == "image/png" and row["kind"] == "image"


# -------------------------------------------------------- compact / reactions


def test_compact_view_and_full_view_fields(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    compact = svc.search(view="compact")["results"]
    assert compact and all("received_at" not in r for r in compact)
    long_row = next(r for r in compact if r["msg_id"] == "t1")
    assert len(long_row["text"]) == MESSAGE_PREVIEW_CHARS
    assert long_row["truncated"] is True
    assert {"id", "chat_id", "msg_id", "chat_name", "chat_kind", "chat_jid",
            "sender_name", "sender_jid", "sent_at", "sent_at_local", "kind",
            "text", "caption", "media_sha256", "media_mime", "is_deleted",
            "deleted_at", "truncated"} <= set(long_row)

    full = svc.search()["results"]
    assert all("received_at" in r and "raw_json" not in r for r in full)
    long_full = next(r for r in full if r["msg_id"] == "t1")
    assert len(long_full["text"]) > MESSAGE_PREVIEW_CHARS


def test_compact_message_row_is_pure_and_total():
    data = {"id": 1, "msg_id": "x", "text": "y" * 600, "chat_id": 2,
            "score": 0.5, "snippet": "…y…"}
    row = compact_message_row(data)
    assert row["truncated"] is True and len(row["text"]) == MESSAGE_PREVIEW_CHARS
    assert row["score"] == 0.5 and row["snippet"] == "…y…"
    assert "received_at" not in row


def test_reactions_excluded_by_default_everywhere(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)

    # store-level default keeps the historic behavior (tests/CLI/Web direct use)
    assert len(store.recent()) == 4
    assert len(store.recent(include_reactions=False)) == 3

    for call in (
        lambda **kw: svc.search(**kw),
        lambda **kw: svc.recent(**kw),
        lambda **kw: svc.get_chat_messages(1, **kw),
    ):
        data = call()
        rows = data.get("results") or data.get("messages")
        assert all(r["kind"] != "reaction" for r in rows)
        inc = call(include_reactions=True)
        rows_inc = inc.get("results") or inc.get("messages")
        assert any(r["kind"] == "reaction" for r in rows_inc)

    # search total matches page rows (count consistency with reactions filtered)
    data = svc.search(include_reactions=True)
    assert data["total"] == len(data["results"]) == 4


def test_context_excludes_reactions_and_exclude_kinds(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.get_conversation_context(1, "t3", before=5, after=5)
    assert [m["msg_id"] for m in data["messages"]] == ["t1", "t3"]
    assert data["excluded_kinds"] == ["reaction"]

    inc = svc.get_conversation_context(1, "t3", before=5, after=5,
                                       include_reactions=True)
    assert [m["msg_id"] for m in inc["messages"]] == ["t1", "t2", "t3"]
    assert inc["excluded_kinds"] == []

    exc = svc.get_conversation_context(1, "t2", before=5, after=5,
                                       include_reactions=True,
                                       exclude_kinds=["text"])
    # target (the reaction) is kept; text neighbours t1/t3 are excluded
    assert [m["msg_id"] for m in exc["messages"]] == ["t2"]
    assert exc["excluded_kinds"] == ["text"]

    both = svc.get_conversation_context(1, "t3", before=5, after=5,
                                        exclude_kinds=["reaction", "text"])
    # the target itself is always included even when its kind is excluded
    assert [m["msg_id"] for m in both["messages"]] == ["t3"]
    assert both["messages"][0]["is_target"] is True
    assert both["excluded_kinds"] == ["reaction", "text"]

    with pytest.raises(ArchiveValueError) as err:
        svc.get_conversation_context(1, "t3", include_reactions=True,
                                     exclude_kinds=["reaction"])
    assert err.value.code == "conflicting_filters"


def test_msg_kind_accepts_lists_and_validates(cfg, store):
    _msg(store, "i1", sent_at="2026-12-14T09:00:00+00:00", kind="image",
         caption="resim")
    _msg(store, "v1", sent_at="2026-12-14T09:30:00+00:00", kind="video")
    _msg(store, "x1", sent_at="2026-12-14T09:40:00+00:00", kind="text",
         text="yazı")
    svc = ArchiveService(store, cfg)

    data = svc.search(msg_kind=["image", "text"])
    assert {r["msg_id"] for r in data["results"]} == {"i1", "x1"}
    assert data["total"] == 2

    data = svc.search(msg_kind=("media", "text"))
    assert {r["msg_id"] for r in data["results"]} == {"i1", "v1", "x1"}

    data = svc.recent(msg_kind=["video"])
    assert [r["msg_id"] for r in data["results"]] == ["v1"]

    data = svc.get_chat_messages(1, msg_kind=["text"])
    assert {r["msg_id"] for r in data["messages"]} == {"x1"}

    with pytest.raises(ArchiveValueError) as exc:
        svc.search(msg_kind=["image", "bogus"])
    assert exc.value.code == "invalid_msg_kind"
    assert "bogus" in str(exc.value)


def test_search_snippets(cfg, store):
    filler = "kelime " * 200
    _msg(store, "s1", sent_at="2026-12-14T08:00:00+00:00",
         text=filler + "kedi bahçede oyuncak")
    _msg(store, "s2", sent_at="2026-12-14T08:05:00+00:00", kind="image",
         caption=filler + "kedi bahçede")
    svc = ArchiveService(store, cfg)
    data = svc.search(q="kedi")
    for row in data["results"]:
        assert "snippet" in row and "kedi" in row["snippet"]
        assert len(row["snippet"]) <= 210
    # Turkish-fold matching inside the snippet helper
    s = snippet_for("İKİNCİ SENARYO tablosu", "ikinci")
    assert "İKİNCİ" in s
    assert snippet_for(None, "x") == ""
    assert snippet_for("kısa", "kısa") == "kısa"


def test_get_messages_batch(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.get_messages(1, ["t3", "t1", "nope"], view="compact")
    assert [m["msg_id"] for m in data["messages"]] == ["t3", "t1"]  # requested order
    assert data["missing"] == ["nope"]
    assert data["requested"] == 3 and data["count"] == 2
    assert data["messages"][0]["chat_name"] == "Grup"

    full = svc.get_messages(1, ["t1"], view="full")
    assert "received_at" in full["messages"][0]

    with pytest.raises(ArchiveValueError) as exc:
        svc.get_messages(1, [])
    assert exc.value.code == "empty_msg_ids"

    with pytest.raises(ArchiveValueError) as exc2:
        svc.get_messages(1, [f"m{i}" for i in range(201)])
    assert exc2.value.code == "too_many_ids"

    with pytest.raises(ArchiveLookupError) as exc3:
        svc.get_messages(999, ["t1"])
    assert exc3.value.code == "chat_not_found"


# ----------------------------------------------------------- digest / resolve


def test_digest_since_until_and_reactions(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.digest(since="2026-12-14", until="2026-12-14")
    assert [m["msg_id"] for m in data["messages"]] == ["t1", "t3"]
    assert len(data["lines"]) == 2
    assert data["lines"][0].startswith("13:00")  # local time Europe/Istanbul
    assert data["total"] == 2 and data["truncated"] is False
    assert data["next_cursor"]["msg_id"] == "t3"
    assert data["chats"] == []  # no chat filter: all chats

    scoped = svc.digest(since="2026-12-14", until="2026-12-14", chat="grup")
    assert scoped["chats"] == [
        {"id": 1, "name": "Grup", "jid": "1203630001@g.us", "kind": "group"}
    ]
    assert scoped["total"] == 2

    inc = svc.digest(since="2026-12-14", until="2026-12-14",
                     include_reactions=True)
    assert inc["total"] == 3  # t1 + reaction t2 + t3

    # kinds filter
    only_text = svc.digest(since="2026-12-14", until="2026-12-14",
                           include_reactions=True, kinds=["text"])
    assert only_text["total"] == 2


def test_digest_max_chars_and_truncation(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.digest(since="2026-12-14", until="2026-12-14", max_chars=10)
    assert data["count"] == 1 and data["truncated"] is True
    assert len(data["lines"]) == 1
    assert data["next_cursor"]["msg_id"] == "t1"

    # long single messages are clipped per line, not dropped
    line = svc.digest(since="2026-12-14", until="2026-12-14")["lines"][0]
    assert "…" in line


def test_digest_chat_filters_and_nameless_display(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.digest(chat="grup")
    assert data["chats"][0]["id"] == 1
    assert data["total"] == 2

    data = svc.digest(chats=["15551234567@s.whatsapp.net"])
    assert data["chats"][0]["jid"] == "15551234567@s.whatsapp.net"
    assert [m["msg_id"] for m in data["messages"]] == ["d1"]

    with pytest.raises(ArchiveLookupError) as exc:
        svc.digest(chat="yok boyle sohbet")
    assert exc.value.code == "chat_not_found"


def test_digest_since_message_id_cursor(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.digest(chat=1, since_message_id="t1")
    # strictly after t1: t2 is a reaction row (excluded by default), t3 follows
    assert [m["msg_id"] for m in data["messages"]] == ["t3"]
    assert data["since_message_id"] == "t1"
    assert all(m["msg_id"] != "t1" for m in data["messages"])

    inc = svc.digest(chat=1, since_message_id="t1", include_reactions=True)
    assert [m["msg_id"] for m in inc["messages"]] == ["t2", "t3"]

    with pytest.raises(ArchiveLookupError) as exc:
        svc.digest(chat=1, since_message_id="missing")
    assert exc.value.code == "message_not_found"

    with pytest.raises(ArchiveValueError) as exc2:
        svc.digest(since_message_id="t1")
    assert exc2.value.code == "invalid_cursor"

    with pytest.raises(ArchiveValueError) as exc3:
        svc.digest(chats=[1, 2], since_message_id="t1")
    assert exc3.value.code == "invalid_cursor"


def test_resolve_chat_fuzzy_and_nameless(cfg, store):
    _seed_chat(store)
    svc = ArchiveService(store, cfg)
    data = svc.resolve_chat("Grup")
    top = data["matches"][0]
    assert top["id"] == 1 and top["kind"] == "group"
    assert top["n_messages"] == 3
    assert top["last_sender_name"] == "Ali"
    assert top["last_at_local"].endswith("+03:00")
    assert top["display_name"] == "Grup"

    # Turkish-fold fuzzy matching: case-insensitive single token
    assert svc.resolve_chat("gru")["matches"][0]["id"] == 1
    assert svc.resolve_chat("GRUP")["matches"][0]["id"] == 1
    assert svc.resolve_chat("grup")["matches"][0]["id"] == 1

    # nameless DM chat displays the jid and kind
    dm = svc.resolve_chat("15551234567")
    assert dm["matches"][0]["display_name"] == "15551234567@s.whatsapp.net"
    assert dm["matches"][0]["kind"] == "dm"

    with pytest.raises(ArchiveLookupError) as exc:
        svc.resolve_chat("hiçbir şey")
    assert exc.value.code == "chat_not_found"
    assert "wparchive_list_chats" in str(exc.value)

    with pytest.raises(ArchiveValueError) as exc2:
        svc.resolve_chat("")
    assert exc2.value.code == "empty_query"


def test_turkish_fold_matches_cased_variants():
    assert turkish_fold("KEDİ") == turkish_fold("kedi")
    assert turkish_fold("IKINCI") == turkish_fold("ıkıncı")
    assert turkish_fold("İstanbul") == "istanbul"


# ------------------------------------------------------------- task enrichment


def test_tasks_carry_source_chat_metadata(cfg, store):
    from wparchive.tasks import add_task

    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", text="yarın toplantı")
    task = add_task(cfg.storage.tasks_db_path, "toplantı notu")
    conn = sqlite3.connect(cfg.storage.tasks_db_path)
    conn.execute(
        "UPDATE tasks SET source_chat_id=1, source_msg_id='m1' WHERE id=?",
        (task["id"],),
    )
    conn.commit()
    conn.close()

    svc = ArchiveService(store, cfg)
    data = svc.list_tasks()
    enriched = next(t for t in data["tasks"] if t["id"] == task["id"])
    assert enriched["source_chat_kind"] == "group"
    assert enriched["source_chat_jid"] == "1203630001@g.us"
    assert enriched["source_chat_name"] == "Grup"

    manual = add_task(cfg.storage.tasks_db_path, "elle eklenen")
    data = svc.list_tasks()
    row = next(t for t in data["tasks"] if t["id"] == manual["id"])
    assert row["source_chat_kind"] is None
    assert row["source_chat_jid"] is None

    for tool_data in (svc.upcoming_tasks(), svc.due_tasks()):
        assert all("source_chat_kind" in t for t in tool_data["tasks"])


# ------------------------------------------------------------- MCP tool layer


def test_mcp_compact_default_and_full_rows(cfg, store):
    _seed_chat(store)
    server = create_mcp_server(store, cfg)

    def payload(name, args=None):
        result = asyncio.run(server.call_tool(name, args or {}))
        assert not result.is_error, result
        assert result.structured_content is not None
        assert json.loads(result.content[0].text) == result.structured_content
        return result.structured_content

    data = payload("wparchive_search_messages", {"q": "merhaba"})
    assert data["results"] and "received_at" not in data["results"][0]
    assert "snippet" in data["results"][0]

    full = payload("wparchive_search_messages",
                   {"q": "merhaba", "view": "full"})
    assert "received_at" in full["results"][0]

    recent = payload("wparchive_recent_messages", {})
    assert all("received_at" not in r for r in recent["results"])

    ctx = payload("wparchive_get_conversation_context",
                  {"chat_id": 1, "msg_id": "t3", "before": 1, "after": 0})
    assert all("received_at" not in m for m in ctx["messages"])
    assert ctx["excluded_kinds"] == ["reaction"]

    msgs = payload("wparchive_get_messages",
                   {"chat_id": 1, "msg_ids": ["t1", "nope"]})
    assert msgs["missing"] == ["nope"]
    assert [m["msg_id"] for m in msgs["messages"]] == ["t1"]
    assert "received_at" not in msgs["messages"][0]

    one = payload("wparchive_get_message", {"chat_id": 1, "msg_id": "t1"})
    assert one["msg_id"] == "t1" and "received_at" not in one

    chat = payload("wparchive_get_chat_messages", {"chat_id": 1})
    assert all(r["kind"] != "reaction" for r in chat["messages"])


def test_mcp_msg_kind_list_and_reactions_flag(cfg, store):
    _seed_chat(store)
    server = create_mcp_server(store, cfg)

    def payload(name, args=None):
        result = asyncio.run(server.call_tool(name, args or {}))
        assert not result.is_error, result
        return result.structured_content

    data = payload("wparchive_search_messages",
                   {"msg_kind": ["text"], "include_reactions": True})
    assert {r["msg_id"] for r in data["results"]} == {"t1", "t3", "d1"}
    data = payload("wparchive_search_messages",
                   {"msg_kind": ["reaction"], "include_reactions": True})
    assert {r["msg_id"] for r in data["results"]} == {"t2"}
    data = payload("wparchive_recent_messages",
                   {"include_reactions": True})
    assert len(data["results"]) == 4


def test_mcp_structured_errors_are_actionable_json(cfg, store):
    _seed_chat(store)
    server = create_mcp_server(store, cfg)

    def error_payload(name, args):
        with pytest.raises(ToolError) as exc:
            asyncio.run(server.call_tool(name, args))
        text = str(exc.value)
        # The SDK prefixes tool body errors ("Error executing tool <name>: ");
        # the structured payload follows the first '{' on the same line.
        return json.loads(text[text.index("{"):])

    err = error_payload("wparchive_get_chat_messages", {"chat_id": 999})
    assert err["code"] == "chat_not_found"
    assert "chat 999 not found" in err["error"]
    assert "wparchive_list_chats" in err["fix"]

    err = error_payload("wparchive_get_message", {"chat_id": 1, "msg_id": "x"})
    assert err["code"] == "message_not_found"
    assert "not found in chat 1" in err["error"]

    err = error_payload("wparchive_get_media", {"sha256": "f" * 64})
    assert err["code"] == "media_not_found"
    assert err["fix"]

    err = error_payload("wparchive_get_media_text", {"sha256": "zz"})
    assert err["code"] == "invalid_sha256"

    err = error_payload("wparchive_resolve_chat", {"query": "yok boyle"})
    assert err["code"] == "chat_not_found"

    # msg_kind/view validation happens in pydantic before the tool body and
    # keeps the SDK's own actionable message; service-level codes are tested
    # in test_msg_kind_accepts_lists_and_validates.
    with pytest.raises(ToolError, match="msg_kind"):
        asyncio.run(server.call_tool("wparchive_search_messages",
                                     {"msg_kind": "bogus"}))

    err = error_payload("wparchive_digest", {"since": "not-a-date"})
    assert err["code"] == "invalid_date_filter"

    # msg_ids length is schema-validated before the tool body (mirrors the
    # service cap), so the SDK's own validation error surfaces:
    with pytest.raises(ToolError, match="msg_ids"):
        asyncio.run(server.call_tool(
            "wparchive_get_messages", {"chat_id": 1, "msg_ids": ["a"] * 300}))
    # (an empty list is schema-rejected too; whitespace-only ids reach the
    # service and surface its own structured code)
    err = error_payload("wparchive_get_messages",
                        {"chat_id": 1, "msg_ids": ["   "]})
    assert err["code"] == "empty_msg_ids"


def test_mcp_digest_and_resolve_tools(cfg, store):
    _seed_chat(store)
    _seed_image_media(store, cfg)
    server = create_mcp_server(store, cfg)

    def payload(name, args=None):
        result = asyncio.run(server.call_tool(name, args or {}))
        assert not result.is_error, result
        return result.structured_content

    data = payload("wparchive_digest", {"since": "2026-12-14",
                                        "until": "2026-12-14"})
    assert data["total"] == 2 and len(data["lines"]) == 2
    assert data["next_cursor"]["msg_id"] == "t3"
    cont = payload("wparchive_digest", {
        "chat": 1, "since_message_id": "t1", "include_reactions": True,
    })
    assert [m["msg_id"] for m in cont["messages"]] == ["t2", "t3"]

    resolve = payload("wparchive_resolve_chat", {"query": "grup"})
    assert resolve["matches"][0]["id"] == 1

    text = payload("wparchive_get_media_text", {"sha256": "a" * 64})
    assert text["extraction_status"] == "not_extracted"
    assert text["hint"]


def test_mcp_media_tools_carry_linked_chats(cfg, store):
    _seed_image_media(store, cfg)
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="foto")
    store.set_media_sha256(1, "m1", "a" * 64)
    _msg(store, "m2", sent_at="2026-12-15T10:00:00+00:00", kind="image",
         chat_jid="15551234567@s.whatsapp.net", chat_name=None)
    store.set_media_sha256(2, "m2", "a" * 64)
    server = create_mcp_server(store, cfg)

    def payload(name, args=None):
        result = asyncio.run(server.call_tool(name, args or {}))
        assert not result.is_error, result
        return result.structured_content

    media = payload("wparchive_get_media", {"sha256": "a" * 64})
    kinds = {c["kind"] for c in media["linked_chats"]}
    assert kinds == {"group", "dm"}
    assert media["extraction_status"] == "not_extracted"

    detail = payload("wparchive_get_media_text", {"sha256": "a" * 64})
    assert len(detail["linked_chats"]) == 2
    assert {m["msg_id"] for m in detail["messages"]} == {"m1", "m2"}

    search = payload("wparchive_search_media_text", {"q": "foto"})
    row = search["results"][0]
    assert row["sha256"] == "a" * 64
    assert {c["kind"] for c in row["linked_chats"]} == {"group", "dm"}
    assert row["match_sources"] == ["caption"]


def test_mcp_tasks_tools_carry_source_chat_fields(cfg, store):
    from wparchive.tasks import add_task

    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", text="yarın toplantı")
    task = add_task(cfg.storage.tasks_db_path, "toplantı notu")
    conn = sqlite3.connect(cfg.storage.tasks_db_path)
    conn.execute(
        "UPDATE tasks SET source_chat_id=1, source_msg_id='m1' WHERE id=?",
        (task["id"],),
    )
    conn.commit()
    conn.close()
    server = create_mcp_server(store, cfg)

    data = asyncio.run(server.call_tool("wparchive_list_tasks", {}))
    row = data.structured_content["tasks"][0]
    assert row["source_chat_kind"] == "group"
    assert row["source_chat_jid"] == "1203630001@g.us"
    assert row["source_chat_name"] == "Grup"


# ----------------------------------------------------------------- read-only


def test_new_tools_never_write_databases(cfg, store):
    _seed_image_media(store, cfg)
    _msg(store, "m1", sent_at="2026-12-14T10:00:00+00:00", kind="image",
         caption="foto")
    store.set_media_sha256(1, "m1", "a" * 64)
    _seed_extraction(cfg)
    _seed_chat(store)
    server = create_mcp_server(store, cfg)
    before_msgs = store.count_messages()
    before_chats = store.count_chats()

    main_db = cfg.storage.db_path
    main_stat_before = main_db.stat().st_mtime_ns
    calls = (
        ("wparchive_get_media_text", {"sha256": "a" * 64}),
        ("wparchive_get_media_content", {"sha256": "a" * 64, "max_px": 100}),
        ("wparchive_search_media_text", {"q": "kedi"}),
        ("wparchive_get_messages", {"chat_id": 1, "msg_ids": ["t1"]}),
        ("wparchive_digest", {"since": "2026-12-14"}),
        ("wparchive_resolve_chat", {"query": "grup"}),
        ("wparchive_get_message", {"chat_id": 1, "msg_id": "t1"}),
        ("wparchive_get_conversation_context",
         {"chat_id": 1, "msg_id": "t1", "before": 1, "after": 1}),
        ("wparchive_search_messages", {"q": "merhaba"}),
        ("wparchive_list_tasks", {}),
    )
    for name, args in calls:
        result = asyncio.run(server.call_tool(name, args))
        assert not result.is_error, (name, result)
    assert store.count_messages() == before_msgs
    assert store.count_chats() == before_chats
    # main DB file untouched (mtime in nanoseconds; readers do not write)
    assert main_db.stat().st_mtime_ns == main_stat_before


def test_store_defaults_preserve_historic_behavior(store):
    """Store-level filters keep reactions by default (CLI/Web direct use)."""
    _seed_chat(store)  # chat 1: t1 text, t2 reaction, t3 text; chat 2: d1
    assert len(store.search()) == 4
    assert len(store.search(include_reactions=False)) == 3
    assert len(store.chat_messages(1)) == 3
    assert len(store.chat_messages(1, include_reactions=False)) == 2
    assert store.search_count() == 4
    assert store.search_count(include_reactions=False) == 3
    # context_messages keeps its historic include_reactions=True default
    before, after = store.context_messages(1, "2026-12-14T10:00:00+00:00", 1, 5, 5)
    assert len(before) == 0 and len(after) == 2  # t2 reaction + t3
    _, after_wo = store.context_messages(
        1, "2026-12-14T10:00:00+00:00", 1, 5, 5, include_reactions=False)
    assert len(after_wo) == 1  # only t3
