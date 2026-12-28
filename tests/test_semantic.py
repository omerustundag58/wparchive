from __future__ import annotations

import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wparchive import normalize as nz
from wparchive import semantic
from wparchive import service as service_mod
from wparchive.__main__ import main
from wparchive.mcp_server import create_mcp_server
from wparchive.semantic import (
    SemanticUnavailable,
    body_for_embedding,
    build_index,
    finalize_vector,
    index_status,
)
from wparchive.service import ArchiveService


class FakeEngine:
    """Deterministic 4d bag-of-keywords embedder; no network/subprocess."""

    calls: list[list[str]] = []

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
        type(self).calls.append(list(texts))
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


def _seed(store) -> dict[str, int]:
    ids = {}

    def add(msg_id, chat_jid, chat_name, text, sent_at, kind="text", caption=None):
        ids[msg_id] = store.store_message(nz.normalize_message({
            "msg_id": msg_id, "chat_jid": chat_jid, "chat_name": chat_name,
            "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
            "sent_at": sent_at, "kind": kind, "text": text, "caption": caption,
        }))

    add("m1", "1203630001@g.us", "Grup", "Evcil hayvanım çok tatlı",
        "2026-12-14T10:00:00+00:00")
    add("m2", "1203630001@g.us", "Grup", "Araba motoru arıza yaptı",
        "2026-12-14T10:05:00+00:00")
    add("m3", "15551234567@s.whatsapp.net", "Kişi", "Sınav takvimi açıklandı",
        "2026-12-14T10:10:00+00:00")
    add("m4", "1203630001@g.us", "Grup", "Kedi gizli notu",
        "2026-12-14T10:15:00+00:00")
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "m4", "chat_jid": "1203630001@g.us"}))
    add("m5", "1203630001@g.us", "Grup", None, "2026-12-14T10:20:00+00:00",
        kind="image", caption="Kedi fotoğrafı")
    add("m6", "1203630001@g.us", "Grup", None, "2026-12-14T10:25:00+00:00",
        kind="audio")
    return ids


def _conf(cfg) -> str:
    path = cfg.storage.root / "semantic-test.toml"
    path.write_text(
        f'[storage]\nroot = "{cfg.storage.root}"\n'
        '[semantic]\nmodel = "fake-model"\ndimensions = 4\nbatch_size = 2\nmin_score = 0.0\n',
        encoding="utf-8",
    )
    return str(path)


def test_body_for_embedding_and_vector_helpers():
    assert body_for_embedding("  merhaba   dünya ", None) == "merhaba dünya"
    assert body_for_embedding("başlık", "başlık") == "başlık"
    assert body_for_embedding("metin", "altyazı") == "metin\naltyazı"
    assert body_for_embedding("x" * 20, None, max_chars=5) == "xxxxx"
    assert body_for_embedding(None, None) == ""

    vec = finalize_vector([3.0, 4.0, 5.0, 6.0], 2)
    assert len(vec) == 2
    assert abs(vec[0] - 0.6) < 1e-6 and abs(vec[1] - 0.8) < 1e-6
    with pytest.raises(SemanticUnavailable, match="dimensions"):
        finalize_vector([1.0, 2.0], 5)


def test_build_index_incremental_rebuild_and_stale(cfg, store):
    _setup(cfg)
    _seed(store)
    stats = build_index(store, cfg, engine=FakeEngine())
    assert stats["total_messages"] == 6
    assert stats["eligible"] == 5          # m6 has no text/caption
    assert stats["embedded"] == 5
    assert stats["indexed"] == 5
    assert stats["batches"] == 3
    assert index_status(cfg)["built"] is True
    assert index_status(cfg)["indexed_messages"] == 5
    assert not list(cfg.storage.semantic_dir.glob("*-journal"))

    # second run: nothing pending -> engine is never constructed/called
    stats2 = build_index(store, cfg, engine=NoCallEngine())
    assert stats2["embedded"] == 0 and stats2["existing"] == 5
    assert stats2["indexed"] == 5

    # new message is embedded incrementally
    store.store_message(nz.normalize_message({
        "msg_id": "m7", "chat_jid": "1203630001@g.us", "chat_name": "Grup",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:30:00+00:00", "kind": "text",
        "text": "Okul öğrencisi yeni takvim",
    }))
    stats3 = build_index(store, cfg, engine=FakeEngine())
    assert stats3["existing"] == 5 and stats3["embedded"] == 1
    assert stats3["indexed"] == 6

    # clearing a message's text removes its stale embedding
    with store._lock, store._conn:
        store._conn.execute("UPDATE messages SET caption = NULL WHERE id = ?",
                            (_seed_id(store, "m6"),))
        store._conn.execute("UPDATE messages SET text = NULL WHERE id = ?",
                            (_seed_id(store, "m1"),))
    stats4 = build_index(store, cfg, engine=NoCallEngine())
    assert stats4["stale_removed"] == 1 and stats4["indexed"] == 5

    # rebuild re-embeds every remaining non-empty message (m1 is now empty)
    stats5 = build_index(store, cfg, rebuild=True, engine=FakeEngine())
    assert stats5["existing"] == 0
    assert stats5["eligible"] == 5 and stats5["embedded"] == 5
    assert stats5["indexed"] == 5


def _seed_id(store, msg_id: str) -> int:
    import sqlite3
    with store._lock:
        row = store._conn.execute(
            "SELECT id FROM messages WHERE msg_id = ?", (msg_id,)
        ).fetchone()
    assert row is not None
    return int(row["id"])


def test_semantic_search_ranking_filters_and_read_only(cfg, store, monkeypatch):
    _setup(cfg)
    ids = _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    service = ArchiveService(store, cfg)

    before_main = store.count_messages()
    data = service.semantic_search("kedi", page_size=10)
    assert data["mode"] == "semantic" and data["model"] == "fake-model"
    assert data["dimensions"] == 4 and data["indexed_messages"] == 5
    assert data["total"] == 5 and data["count"] == 5
    scores = [r["score"] for r in data["results"]]
    assert scores == sorted(scores, reverse=True)
    top_ids = [r["msg_id"] for r in data["results"][:3]]
    assert set(top_ids) == {"m1", "m4", "m5"}
    assert all("raw_json" not in r for r in data["results"])
    assert all("score" in r for r in data["results"])

    # deleted originals are searchable / filterable
    deleted = service.semantic_search("kedi", deleted=True)
    assert deleted["total"] == 1 and deleted["results"][0]["msg_id"] == "m4"

    # chat kind / msg kind / chat / date / sender filters
    dm = service.semantic_search("okul", kind="dm")
    assert dm["total"] == 1 and dm["results"][0]["msg_id"] == "m3"
    img = service.semantic_search("kedi", msg_kind="image")
    assert img["total"] == 1 and img["results"][0]["msg_id"] == "m5"
    chat = service.semantic_search("araba", chat="1203630001@g.us", min_score=0.5)
    assert chat["total"] == 1 and chat["results"][0]["msg_id"] == "m2"
    dated = service.semantic_search("kedi", date_from="2026-12-14", date_to="2026-12-14")
    assert dated["total"] == 5
    sender = service.semantic_search("kedi", sender="Ali", min_score=0.5)
    assert sender["total"] == 3
    assert all(r["score"] >= 0.5 for r in sender["results"])

    page2 = service.semantic_search("kedi", min_score=0.5, page=2, page_size=2)
    assert page2["total"] == 3 and page2["count"] == 1

    # read-only: no messages/embeddings changed by queries
    assert store.count_messages() == before_main
    assert index_status(cfg)["indexed_messages"] == 5
    svc_stats = service.stats()
    assert svc_stats["semantic"]["built"] is True
    assert svc_stats["semantic"]["indexed_messages"] == 5

    with pytest.raises(ValueError, match="must not be empty"):
        service.semantic_search("   ")


def test_semantic_search_errors_index_missing_and_mismatch(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    service = ArchiveService(store, cfg)
    with pytest.raises(SemanticUnavailable, match="semantic-index"):
        service.semantic_search("kedi")

    build_index(store, cfg, engine=FakeEngine())
    cfg.semantic.dimensions = 8
    with pytest.raises(SemanticUnavailable, match="--rebuild"):
        service.semantic_search("kedi")
    assert index_status(cfg).get("stale_config") is True


def test_semantic_cli_search_and_index(cfg, store, capsys, monkeypatch):
    _setup(cfg)
    _seed(store)
    conf = _conf(cfg)
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    monkeypatch.setattr(semantic, "EmbeddingEngine", FakeEngine)

    assert main(["-c", conf, "semantic-index", "--rebuild", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["embedded"] == 5 and stats["indexed"] == 5

    assert main(["-c", conf, "search", "kedi", "--semantic", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "semantic" and data["total"] == 5
    assert {"m1", "m4", "m5"} <= {r["msg_id"] for r in data["results"][:3]}
    assert "score" in data["results"][0]

    assert main(["-c", conf, "search", "kedi", "--semantic", "--min-score", "0.5"]) == 0
    out = capsys.readouterr().out
    assert "3 result(s)" in out and "anlamsal" in out

    assert main(["-c", conf, "search", "kedi", "--semantic",
                 "--type", "image", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [r["msg_id"] for r in data["results"]] == ["m5"]

    # no query -> rc 1, stderr message
    assert main(["-c", conf, "search", "--semantic"]) == 1
    assert "must not be empty" in capsys.readouterr().err

    # incremental index with no changes succeeds without invoking engine
    assert main(["-c", conf, "semantic-index", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["embedded"] == 0 and stats["indexed"] == 5


def test_semantic_missing_index_cli_and_mcp(cfg, store, capsys, monkeypatch):
    _setup(cfg)
    _seed(store)
    conf = _conf(cfg)
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    assert main(["-c", conf, "search", "kedi", "--semantic"]) == 1
    assert "semantic-index" in capsys.readouterr().err

    server = create_mcp_server(store, cfg)
    with pytest.raises(ToolError, match="semantic-index"):
        asyncio.run(server.call_tool(
            "wparchive_semantic_search", {"q": "kedi"}))


def test_semantic_mcp_tool_filters_and_readonly(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    server = create_mcp_server(store, cfg)
    before = store.count_messages(), store.count_deleted()

    result = asyncio.run(server.call_tool(
        "wparchive_semantic_search", {"q": "kedi", "kind": "group"}))
    assert not result.is_error
    data = result.structured_content
    assert data["mode"] == "semantic"
    assert data["total"] == 4  # m1,m2,m4,m5 in group; m3 is dm
    assert set(r["msg_id"] for r in data["results"][:3]) == {"m1", "m4", "m5"}
    assert data["results"][0]["score"] >= data["results"][-1]["score"]

    result = asyncio.run(server.call_tool(
        "wparchive_semantic_search", {"q": "kedi", "deleted": True}))
    data = result.structured_content
    assert data["total"] == 1 and data["results"][0]["msg_id"] == "m4"

    result = asyncio.run(server.call_tool(
        "wparchive_semantic_search",
        {"q": "kedi", "min_score": 0.5, "page_size": 2}))
    data = result.structured_content
    assert data["total"] == 3 and data["count"] == 2

    assert (store.count_messages(), store.count_deleted()) == before


def test_semantic_web_ui_and_json(cfg, store, monkeypatch):
    from fastapi.testclient import TestClient
    from wparchive.web import create_app

    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    client = TestClient(create_app(store, cfg))

    r = client.get("/search", params={"q": "kedi", "mode": "semantic"})
    assert r.status_code == 200
    data = r.json()
    assert data["mode"] == "semantic" and data["total"] == 5
    assert "score" in data["results"][0]

    r = client.get("/search", params={"q": "kedi", "mode": "semantic",
                                      "msg_kind": "image"})
    assert [m["msg_id"] for m in r.json()["results"]] == ["m5"]

    r = client.get("/", params={"q": "kedi", "mode": "semantic"})
    assert r.status_code == 200
    assert "anlamsal sonuç" in r.text and "benzerlik" in r.text
    assert "Evcil hayvanım" in r.text
    assert 'value="semantic" selected' in r.text

    # missing query / missing index -> friendly UI, not 500
    r = client.get("/", params={"mode": "semantic"})
    assert r.status_code == 200 and "kullanılamıyor" in r.text
    assert client.get("/search", params={"q": "kedi", "mode": "semantic"}).status_code == 200
    cfg.storage.semantic_db_path.unlink()
    r = client.get("/search", params={"q": "kedi", "mode": "semantic"})
    assert r.status_code == 400 and "semantic-index" in r.json()["detail"]


def test_embedding_engine_external_server_unreachable():
    from wparchive.config import SemanticConfig
    from wparchive.semantic import EmbeddingEngine

    engine = EmbeddingEngine(SemanticConfig(url="http://127.0.0.1:1"))
    with pytest.raises(SemanticUnavailable, match="not reachable"):
        engine.embed_texts(["hello"], query=True)
    engine.close()


def test_normalize_vector_rejects_zero_and_non_finite():
    from wparchive.semantic import normalize_vector

    for bad in ([0.0, 0.0], [float("nan"), 1.0], [float("inf"), 1.0]):
        with pytest.raises(SemanticUnavailable, match="zero/non-finite"):
            normalize_vector(bad)
    with pytest.raises(SemanticUnavailable, match="empty vector"):
        normalize_vector([])


def test_pooling_and_model_file_change_invalidate_index(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    service = ArchiveService(store, cfg)

    cfg.semantic.pooling = "mean"
    with pytest.raises(SemanticUnavailable, match="--rebuild"):
        service.semantic_search("kedi")
    status = index_status(cfg)
    assert status["stale_config"] is True
    assert status["built_pooling"] == "last"

    cfg.semantic.pooling = "last"
    cfg.semantic.model_path = str(cfg.storage.root / "other-model.gguf")
    with pytest.raises(SemanticUnavailable, match="different model file"):
        service.semantic_search("kedi")
    assert index_status(cfg)["stale_config"] is True

    # Rebuilding with the new file identity clears the stale flag.
    build_index(store, cfg, engine=FakeEngine(), rebuild=True)
    assert index_status(cfg).get("stale_config") is not True


def test_corrupt_vector_blob_is_friendly_error(cfg, store, monkeypatch):
    import sqlite3

    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    conn = sqlite3.connect(cfg.storage.semantic_db_path)
    try:
        conn.execute(
            "UPDATE embeddings SET vector = ? WHERE message_id = ?",
            (b"\x00\x01", _seed_id(store, "m1")),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(SemanticUnavailable, match="corrupt vector"):
        ArchiveService(store, cfg).semantic_search("kedi")


def test_semantic_db_page_size_and_subset_vectors(cfg, store):
    from wparchive.semantic import _SemanticDB

    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    db = _SemanticDB(cfg.storage.semantic_db_path, readonly=True)
    try:
        assert db.page_size() == 8192
        id1 = _seed_id(store, "m1")
        vecs = db.vectors_for_ids([id1], "fake-model", 4)
        assert set(vecs) == {id1}
        assert db.vectors_for_ids([], "fake-model", 4) == {}
    finally:
        db.close()


def test_build_index_clamps_batch_size(cfg, store):
    _setup(cfg)
    _seed(store)
    stats = build_index(store, cfg, engine=FakeEngine(), batch_size=999)
    assert stats["embedded"] == 5 and stats["batches"] == 1


def test_semantic_disabled_cli(cfg, store, capsys):
    _setup(cfg)
    _seed(store)
    conf = cfg.storage.root / "disabled.toml"
    conf.write_text(
        f'[storage]\nroot = "{cfg.storage.root}"\n'
        '[semantic]\nenabled = false\nmodel = "fake-model"\ndimensions = 4\n',
        encoding="utf-8",
    )
    assert main(["-c", str(conf), "semantic-index"]) == 1
    assert "disabled" in capsys.readouterr().err
    assert main(["-c", str(conf), "search", "kedi", "--semantic"]) == 1
    assert "disabled" in capsys.readouterr().err


def test_semantic_web_shares_single_engine(cfg, store, monkeypatch):
    from fastapi.testclient import TestClient
    from wparchive.web import create_app

    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    app = create_app(store, cfg)
    with TestClient(app) as client:
        assert client.get("/search", params={"q": "kedi", "mode": "semantic"}).status_code == 200
        eng = app.state.archive_service._engine
        assert isinstance(eng, FakeEngine) and not eng.closed
        assert client.get(
            "/search", params={"q": "araba", "mode": "semantic"}
        ).status_code == 200
        assert app.state.archive_service._engine is eng
        assert eng.closed is False
    assert eng.closed is True


def test_embedding_engine_refuses_wrong_or_unverifiable_server(monkeypatch, tmp_path):
    from wparchive.config import SemanticConfig
    from wparchive.semantic import EmbeddingEngine

    model = tmp_path / "model.gguf"
    model.write_bytes(b"fake model")
    cfg = SemanticConfig(url="http://127.0.0.1:9", model_path=str(model))
    engine = EmbeddingEngine(cfg)
    monkeypatch.setattr(engine, "_is_healthy", lambda: True)
    monkeypatch.setattr(
        engine, "_probe_model_path",
        lambda: (True, str(tmp_path / "other.gguf")),
    )
    with pytest.raises(SemanticUnavailable, match="different model"):
        engine.ensure_server()
    monkeypatch.setattr(engine, "_probe_model_path", lambda: (False, "HTTP 404"))
    with pytest.raises(SemanticUnavailable, match="could not verify"):
        engine.ensure_server()
    monkeypatch.setattr(engine, "_probe_model_path", lambda: (True, str(model)))
    engine.ensure_server()  # matching model is adopted without spawning
    assert engine._proc is None
    engine.close()
