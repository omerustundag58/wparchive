"""Media text (OCR/transcript) in the semantic index and search.

The extraction sidecar (<root>/extract/text.sqlite, status ok rows) is
chunked and embedded into the semantic index keyed by media sha256; search
surfaces those hits with scores, snippets and the linked messages. All tests
run offline with the deterministic FakeEngine.
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wparchive import normalize as nz
from wparchive.extract import _connect_rw, _save_extraction
from wparchive.mcp_server import create_mcp_server
from wparchive.semantic import (
    build_index,
    index_status,
    media_text_chunks,
    sidecar_texts,
)
from wparchive.service import ArchiveService


class FakeEngine:
    """Deterministic 4d bag-of-keywords embedder (same scheme as test_semantic)."""

    def __init__(self, cfg=None, logger=None):
        self.cfg = cfg
        self.closed = False

    @staticmethod
    def _vector(text: str) -> list[float]:
        s = text.lower()
        return [
            1.0 if any(w in s for w in ("kedi", "cat", "hayvan", "evcil")) else 0.0,
            1.0 if any(w in s for w in ("araba", "motor", "araç", "tamir")) else 0.0,
            1.0 if any(w in s for w in ("sınav", "okul", "öğrenci", "takvim")) else 0.0,
            0.05,
        ]

    def embed_texts(self, texts, *, query=False):
        return [self._vector(t) for t in texts]

    def embed_query(self, query):
        return self.embed_texts([query], query=True)[0]

    def close(self):
        self.closed = True


class NoCallEngine(FakeEngine):
    def embed_texts(self, texts, *, query=False):
        raise AssertionError("engine must not be called when nothing needs embedding")


def _setup(cfg):
    cfg.semantic.model = "fake-model"
    cfg.semantic.dimensions = 4
    cfg.semantic.batch_size = 2
    cfg.semantic.min_score = 0.0


SHA_IMG = "b" * 64       # OCR text mentions kedi -> query "kedi raporu"
SHA_AUDIO = "c" * 64     # transcript mentions sinav -> query "sınav notları"
SHA_DM = "d" * 64        # OCR text mentions tamir, linked to a dm message
SHA_DEL = "e" * 64       # OCR text mentions kedi, linked to a deleted message

OCR_IMG = "Kedi veteriner raporu 2026 fatura"
OCR_AUDIO = "Toplantı notları yarın sınav"
OCR_DM = "Araba tamir faturası"
OCR_DEL = "Kedi veterinere gitti"


def _add_media_row(store, sha: str, mime: str) -> None:
    store.upsert_media({
        "sha256": sha, "path": f"/tmp/not-there-{sha[:4]}.bin", "mime": mime,
        "orig_size": 100, "stored_size": 70, "compressed": 1,
    })


def _seed(store) -> None:
    """Messages + media rows; media text lives only in the sidecar."""
    _add_media_row(store, SHA_IMG, "image/webp")
    _add_media_row(store, SHA_AUDIO, "audio/ogg")
    _add_media_row(store, SHA_DM, "image/jpeg")
    _add_media_row(store, SHA_DEL, "image/webp")

    def add(msg_id, chat_jid, chat_name, text, sent_at, kind="text",
            caption=None, sha=None):
        store.store_message(nz.normalize_message({
            "msg_id": msg_id, "chat_jid": chat_jid, "chat_name": chat_name,
            "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
            "sent_at": sent_at, "kind": kind, "text": text, "caption": caption,
        }), media_sha256=sha)

    add("m1", "1203630001@g.us", "Grup", "Kedi gizli notu",
        "2026-12-14T10:00:00+00:00")
    add("m2", "1203630001@g.us", "Grup", None, "2026-12-14T10:05:00+00:00",
        kind="image", caption="tatil fotoğrafı", sha=SHA_IMG)
    add("m3", "1203630001@g.us", "Grup", None, "2026-12-14T10:10:00+00:00",
        kind="audio", sha=SHA_AUDIO)
    add("m4", "15551234567@s.whatsapp.net", "Kişi", None,
        "2026-12-14T10:15:00+00:00", kind="image", sha=SHA_DM)
    add("m5", "1203630001@g.us", "Grup", None, "2026-12-14T10:20:00+00:00",
        kind="image", caption="eskiler", sha=SHA_DEL)
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "m5", "chat_jid": "1203630001@g.us"}))


def _write_sidecar(cfg, rows: list[tuple[str, str, str, str]]) -> None:
    """rows: (sha, kind, engine, text) written as status-ok extractions."""
    conn = _connect_rw(cfg.storage.extract_db_path)
    try:
        for sha, kind, engine, text in rows:
            _save_extraction(
                conn, sha=sha, kind=kind, engine=engine, lang="tur+eng",
                text=text, status="ok", error="",
                ts="2026-12-15T00:00:00+00:00",
            )
    finally:
        conn.close()


def _default_sidecar(cfg) -> None:
    _write_sidecar(cfg, [
        (SHA_IMG, "image", "tesseract", OCR_IMG),
        (SHA_AUDIO, "audio", "whisper", OCR_AUDIO),
        (SHA_DM, "image", "tesseract", OCR_DM),
        (SHA_DEL, "image", "tesseract", OCR_DEL),
    ])


def _delete_sidecar_row(cfg, sha: str) -> None:
    conn = sqlite3.connect(cfg.storage.extract_db_path)
    try:
        conn.execute("DELETE FROM extractions WHERE sha256 = ?", (sha,))
        conn.commit()
    finally:
        conn.close()


def _update_sidecar_text(cfg, sha: str, text: str) -> None:
    conn = sqlite3.connect(cfg.storage.extract_db_path)
    try:
        conn.execute(
            "UPDATE extractions SET text = ?, chars = ? WHERE sha256 = ?",
            (text, len(text), sha),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- chunking


def test_media_text_chunks_dedupes_splits_and_caps():
    assert media_text_chunks(None) == []
    assert media_text_chunks("   \n  ") == []
    assert media_text_chunks("tek satır") == ["tek satır"]

    # duplicate lines (OCR noise) are dropped, order preserved
    assert media_text_chunks("a\nb\na\n b \nc") == ["a\nb\nc"]

    # split at line boundaries, every chunk <= max_chars
    chunks = media_text_chunks("abcdef\nghij\nklmnop\nrs", max_chars=7)
    assert chunks == ["abcdef", "ghij", "klmnop", "rs"]

    # an over-long single line is hard-split
    hard = media_text_chunks("x" * 25, max_chars=10)
    assert hard == ["x" * 10, "x" * 10, "x" * 5]

    # chunk count is capped deterministically
    capped = media_text_chunks(
        "\n".join(f"line-{i:02d} padding padding" for i in range(40)),
        max_chars=20, max_chunks=5,
    )
    assert len(capped) == 5

    # max_chars <= 0 disables chunking (one blob)
    assert media_text_chunks("a\nb", max_chars=0) == ["a\nb"]


def test_sidecar_texts_readonly_and_tolerant(cfg):
    path = cfg.storage.extract_db_path
    # missing sidecar: no texts, no files created
    assert sidecar_texts(path) == {}
    assert not path.exists()

    # only status-ok rows with text are returned
    _default_sidecar(cfg)
    texts = sidecar_texts(path)
    assert set(texts) == {SHA_IMG, SHA_AUDIO, SHA_DM, SHA_DEL}
    assert texts[SHA_IMG] == OCR_IMG

    _write_sidecar(cfg, [("f" * 64, "image", "tesseract", "")])  # empty text
    conn = _connect_rw(path)
    try:
        _save_extraction(
            conn, sha="a" * 64, kind="image", engine="tesseract", lang="",
            text="gizli içerik", status="error", error="boom",
            ts="2026-12-15T00:00:00+00:00",
        )
    finally:
        conn.close()
    assert set(sidecar_texts(path)) == {SHA_IMG, SHA_AUDIO, SHA_DM, SHA_DEL}

    # empty file / garbage file: tolerated as "no texts"
    path.unlink()
    path.write_bytes(b"")
    assert sidecar_texts(path) == {}
    path.write_bytes(b"not a sqlite database at all")
    assert sidecar_texts(path) == {}


# ---------------------------------------------------------------- indexing


def test_build_index_includes_media_chunks_incrementally(cfg, store):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    stats = build_index(store, cfg, engine=FakeEngine())
    # 4 text/caption messages (m3 audio and m5 image carry caption/text;
    # m2..m5 have captions or none) -> messages: m1 + m2 + m5 captions
    assert stats["embedded"] == 3
    assert stats["media_total"] == 4
    assert stats["media_embedded"] == 4  # one chunk per short extraction
    assert stats["media_indexed"] == 4
    assert stats["media_chunks_indexed"] == 4
    assert stats["media_stale_removed"] == 0

    status = index_status(cfg)
    assert status["indexed_media"] == 4
    assert status["indexed_media_chunks"] == 4

    # nothing changed: neither messages nor media are re-embedded
    stats2 = build_index(store, cfg, engine=NoCallEngine())
    assert stats2["embedded"] == 0 and stats2["media_embedded"] == 0
    assert stats2["media_indexed"] == 4

    # changed sidecar text re-embeds only that media item (chunk boundaries
    # shift: the 1219-char line becomes one max_chars chunk + a remainder)
    _update_sidecar_text(cfg, SHA_AUDIO, "yeni sınav notları " + "ok" * 600)
    stats3 = build_index(store, cfg, engine=FakeEngine())
    assert stats3["embedded"] == 0
    assert stats3["media_embedded"] == 2
    assert stats3["media_indexed"] == 4

    # a removed sidecar row becomes a stale media embedding
    _delete_sidecar_row(cfg, SHA_DM)
    stats4 = build_index(store, cfg, engine=NoCallEngine())
    assert stats4["media_stale_removed"] == 1
    assert stats4["media_indexed"] == 3
    assert stats4["media_embedded"] == 0

    # missing sidecar: message indexing still works, media contributes nothing
    cfg.storage.extract_db_path.unlink()
    stats5 = build_index(store, cfg, engine=FakeEngine(), rebuild=True)
    assert stats5["media_total"] == 0 and stats5["media_indexed"] == 0
    assert stats5["embedded"] == 3 and stats5["indexed"] == 3


def test_build_index_rebuild_and_config_change_clear_media(cfg, store):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    build_index(store, cfg, engine=FakeEngine())

    # --rebuild clears and re-embeds both message and media vectors
    stats = build_index(store, cfg, engine=FakeEngine(), rebuild=True)
    assert stats["existing"] == 0
    assert stats["embedded"] == 3
    assert stats["media_embedded"] == 4 and stats["media_indexed"] == 4

    # a config-signature change clears media embeddings too
    cfg.semantic.pooling = "mean"
    stats2 = build_index(store, cfg, engine=FakeEngine())
    assert stats2["media_embedded"] == 4
    assert index_status(cfg).get("stale_config") is not True


def test_build_index_chunks_long_extractions(cfg, store):
    _setup(cfg)
    cfg.semantic.max_chars = 60
    _seed(store)
    long_text = "\n".join(
        f"fatura satırı {i:02d} bazı ek kelimeler burada" for i in range(6)
    )
    _write_sidecar(cfg, [(SHA_IMG, "image", "tesseract", long_text)])
    expected = len(media_text_chunks(long_text, 60))
    assert expected >= 2

    stats = build_index(store, cfg, engine=FakeEngine())
    assert stats["media_embedded"] == expected
    assert stats["media_chunks_indexed"] == expected

    db = sqlite3.connect(cfg.storage.semantic_db_path)
    try:
        rows = db.execute(
            "SELECT chunk_index, length(vector) FROM media_embeddings "
            "WHERE sha256 = ? ORDER BY chunk_index", (SHA_IMG,)
        ).fetchall()
    finally:
        db.close()
    assert [r[0] for r in rows] == list(range(expected))
    assert all(r[1] == 4 * cfg.semantic.dimensions for r in rows)


# ------------------------------------------------------------------ search


def _service(cfg, store, monkeypatch) -> ArchiveService:
    import wparchive.service as service_mod

    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    return ArchiveService(store, cfg)


def test_semantic_search_finds_ocr_text_and_applies_filters(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    build_index(store, cfg, engine=FakeEngine())
    service = _service(cfg, store, monkeypatch)
    before = (store.count_messages(), store.count_deleted())

    data = service.semantic_search("kedi raporu", min_score=0.5, page_size=10)
    assert data["mode"] == "semantic"
    assert data["media_total"] == 2
    assert [h["sha256"] for h in data["media_results"]] == [SHA_IMG, SHA_DEL]
    hit = data["media_results"][0]
    assert hit["score"] >= 0.5
    assert hit["kind"] == "image"
    assert hit["mime"] == "image/webp"
    assert hit["extraction_status"] == "ok"
    assert "Kedi" in hit["snippet"]
    assert hit["messages"][0]["msg_id"] == "m2"
    assert hit["messages"][0]["chat_id"] == data["results"][0]["chat_id"]
    assert hit["linked_chats"] and hit["linked_chats"][0]["kind"] == "group"
    # message results are unchanged: only m1's own text matches
    assert [r["msg_id"] for r in data["results"]] == ["m1"]

    # deleted filter applies through the linked message
    data = service.semantic_search("kedi raporu", min_score=0.5, deleted=False)
    assert [h["sha256"] for h in data["media_results"]] == [SHA_IMG]
    data = service.semantic_search("kedi raporu", min_score=0.5, deleted=True)
    assert [h["sha256"] for h in data["media_results"]] == [SHA_DEL]
    assert data["media_results"][0]["messages"][0]["msg_id"] == "m5"

    # msg_kind filter applies through the linked message
    data = service.semantic_search("sınav notları", min_score=0.5, msg_kind="audio")
    assert [h["sha256"] for h in data["media_results"]] == [SHA_AUDIO]
    assert data["media_results"][0]["kind"] == "audio"
    data = service.semantic_search("sınav notları", min_score=0.5, msg_kind="image")
    assert data["media_results"] == []

    # chat filter applies through the linked message (sha DM lives in a dm)
    data = service.semantic_search("tamir faturası", min_score=0.5)
    assert [h["sha256"] for h in data["media_results"]] == [SHA_DM]
    data = service.semantic_search(
        "tamir faturası", min_score=0.5, chat="1203630001@g.us")
    assert data["media_results"] == []
    data = service.semantic_search(
        "tamir faturası", min_score=0.5, chat="15551234567@s.whatsapp.net")
    assert [h["sha256"] for h in data["media_results"]] == [SHA_DM]

    # date filter applies through the linked message
    data = service.semantic_search(
        "kedi raporu", min_score=0.5, date_from="2026-12-14", date_to="2026-12-14")
    assert data["media_total"] == 2
    data = service.semantic_search(
        "kedi raporu", min_score=0.5, date_to="2026-12-13")
    assert data["media_results"] == []

    # has_media=False excludes media hits entirely
    data = service.semantic_search("kedi raporu", min_score=0.5, has_media=False)
    assert data["media_results"] == []

    # media hits paginate with the same page/page_size window
    data = service.semantic_search(
        "kedi raporu", min_score=0.5, page=2, page_size=1)
    assert data["media_total"] == 2
    assert [h["sha256"] for h in data["media_results"]] == [SHA_DEL]

    # each media sha appears at most once (chunks collapse into one hit)
    data = service.semantic_search("kedi raporu", min_score=0.0, page_size=200)
    shas = [h["sha256"] for h in data["media_results"]]
    assert len(shas) == len(set(shas))

    # read-only: neither the main DB nor the index/sidecar changed
    assert (store.count_messages(), store.count_deleted()) == before
    assert index_status(cfg)["indexed_media"] == 4


def test_semantic_media_hits_survive_missing_sidecar(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    build_index(store, cfg, engine=FakeEngine())
    cfg.storage.extract_db_path.unlink()  # sidecar removed after indexing
    service = _service(cfg, store, monkeypatch)

    data = service.semantic_search("kedi raporu", min_score=0.5)
    assert data["media_total"] == 2
    hit = data["media_results"][0]
    assert hit["extraction_status"] == "not_extracted"
    assert hit["snippet"] == ""
    assert hit["mime"] == "image/webp"
    assert hit["messages"][0]["msg_id"] == "m2"


def test_search_paths_write_nothing(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    build_index(store, cfg, engine=FakeEngine())
    service = _service(cfg, store, monkeypatch)

    semantic_bytes = cfg.storage.semantic_db_path.read_bytes()
    sidecar_bytes = cfg.storage.extract_db_path.read_bytes()
    counts = (store.count_messages(), store.count_deleted(), store.count_chats())

    service.semantic_search("kedi raporu", min_score=0.5)
    service.semantic_search("sınav notları", min_score=0.0)
    service.hybrid_search("kedi raporu", min_score=0.5)

    assert cfg.storage.semantic_db_path.read_bytes() == semantic_bytes
    assert cfg.storage.extract_db_path.read_bytes() == sidecar_bytes
    assert (store.count_messages(), store.count_deleted(),
            store.count_chats()) == counts
    # no leftover journals in the read-only dirs
    assert not list(cfg.storage.semantic_dir.glob("*-journal*"))
    assert not list(cfg.storage.extract_dir.glob("*-journal*"))


# ------------------------------------------------------------------ hybrid


def test_hybrid_search_includes_media_hits_with_citations(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    build_index(store, cfg, engine=FakeEngine())
    service = _service(cfg, store, monkeypatch)
    before = (store.count_messages(), store.count_deleted())

    data = service.hybrid_search("kedi raporu", min_score=0.5)
    assert data["mode"] == "hybrid"
    assert data["semantic_available"] is True
    # FTS cannot match ("raporu" appears nowhere in message text)
    assert data["fts_candidates"] == 0
    # message hits: m1; media-mapped messages: m2, m5
    assert data["semantic_candidates"] == 3
    assert data["media_candidates"] == 2 and data["media_total"] == 2
    assert [r["msg_id"] for r in data["results"]] == ["m1", "m2", "m5"]
    by_id = {r["msg_id"]: r for r in data["results"]}
    assert by_id["m2"]["fts_rank"] is None
    assert by_id["m2"]["semantic_rank"] == 2
    assert by_id["m2"]["semantic_score"] >= 0.5
    assert by_id["m5"]["semantic_rank"] == 3

    # media hits carry citation fields
    assert [h["sha256"] for h in data["media_results"]] == [SHA_IMG, SHA_DEL]
    hit = data["media_results"][0]
    assert hit["score"] >= 0.5
    assert hit["messages"][0]["msg_id"] == "m2"
    assert "Kedi" in hit["snippet"]
    assert hit["linked_chats"][0]["jid"] == "1203630001@g.us"

    # deleted=False drops the media hit behind the deleted message
    data = service.hybrid_search("kedi raporu", min_score=0.5, deleted=False)
    assert [h["sha256"] for h in data["media_results"]] == [SHA_IMG]
    assert data["media_candidates"] == 1
    assert "m5" not in {r["msg_id"] for r in data["results"]}

    assert (store.count_messages(), store.count_deleted()) == before


def test_hybrid_media_fusion_uses_message_text_first(cfg, store, monkeypatch):
    """A message matched by its own text keeps its semantic entry; a media
    hit behind the same message does not create a duplicate fused rank."""
    _setup(cfg)
    _seed(store)
    sha_own = "1" * 64  # linked ONLY to m1, OCR text == m1's own text
    _write_sidecar(cfg, [(sha_own, "image", "tesseract", "Kedi gizli notu")])
    _add_media_row(store, sha_own, "image/webp")
    store.set_media_sha256(1, "m1", sha_own)
    build_index(store, cfg, engine=FakeEngine())
    service = _service(cfg, store, monkeypatch)

    data = service.hybrid_search("kedi", min_score=0.5)
    m1_rows = [r for r in data["results"] if r["msg_id"] == "m1"]
    assert len(m1_rows) == 1
    assert m1_rows[0]["semantic_rank"] == 1
    assert data["media_candidates"] == 1
    hit = data["media_results"][0]
    assert hit["sha256"] == sha_own
    assert hit["messages"][0]["msg_id"] == "m1"


def test_hybrid_fallback_has_no_media_results(cfg, store):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    service = ArchiveService(store, cfg)  # no index built

    data = service.hybrid_search("kedi raporu")
    assert data["semantic_available"] is False
    assert "semantic-index" in data["semantic_error"]
    assert data["media_candidates"] == 0
    assert data["media_total"] == 0
    assert data["media_results"] == []


# --------------------------------------------------------------------- MCP


def test_mcp_semantic_and_hybrid_expose_media_results(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    _default_sidecar(cfg)
    build_index(store, cfg, engine=FakeEngine())
    _service(cfg, store, monkeypatch)
    server = create_mcp_server(store, cfg)
    before = (store.count_messages(), store.count_deleted())

    result = asyncio.run(server.call_tool(
        "wparchive_semantic_search",
        {"q": "kedi raporu", "min_score": 0.5},
    ))
    assert not result.is_error
    data = result.structured_content
    assert data["mode"] == "semantic"
    assert data["media_total"] == 2
    assert len(data["media_results"]) == 2
    hit = data["media_results"][0]
    assert hit["sha256"] == SHA_IMG
    assert hit["messages"][0]["msg_id"] == "m2"
    assert "Kedi" in hit["snippet"]
    assert hit["mime"] == "image/webp"
    # existing message fields/behavior unchanged
    assert data["results"][0]["msg_id"] == "m1"
    assert "score" in data["results"][0]

    result = asyncio.run(server.call_tool(
        "wparchive_hybrid_search",
        {"q": "kedi raporu", "min_score": 0.5},
    ))
    assert not result.is_error
    data = result.structured_content
    assert data["mode"] == "hybrid"
    assert data["media_candidates"] == 2
    assert data["media_results"][0]["sha256"] == SHA_IMG
    assert {r["msg_id"] for r in data["results"]} == {"m1", "m2", "m5"}

    # fallback keeps the response schema coherent
    cfg.storage.semantic_db_path.unlink()
    result = asyncio.run(server.call_tool(
        "wparchive_hybrid_search", {"q": "kedi raporu"}))
    data = result.structured_content
    assert data["semantic_available"] is False
    assert data["media_results"] == []

    # empty query still errors on both tools
    with pytest.raises(ToolError, match="must not be empty"):
        asyncio.run(server.call_tool("wparchive_semantic_search", {"q": " "}))
    assert (store.count_messages(), store.count_deleted()) == before
