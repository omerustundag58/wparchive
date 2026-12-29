"""Hybrid search (FTS5 + semantic merged via RRF) and local-time handling."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wparchive import normalize as nz
from wparchive import service as service_mod
from wparchive.__main__ import main
from wparchive.mcp_server import create_mcp_server
from wparchive.semantic import build_index, index_status
from wparchive.service import (
    ArchiveService,
    local_day_bounds,
    normalize_date_bound,
    resolve_tz,
    to_local_iso,
)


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


def _setup(cfg):
    cfg.semantic.model = "fake-model"
    cfg.semantic.dimensions = 4
    cfg.semantic.batch_size = 2
    cfg.semantic.min_score = 0.0


def _seed(store) -> None:
    def add(msg_id, chat_jid, chat_name, text, sent_at, kind="text", caption=None):
        store.store_message(nz.normalize_message({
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


def _seed_text(store, msg_id: str, text: str, sent_at: str) -> None:
    store.store_message(nz.normalize_message({
        "msg_id": msg_id, "chat_jid": "1203630001@g.us", "chat_name": "Grup",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": sent_at, "kind": "text", "text": text,
    }))


def _conf(cfg) -> str:
    path = cfg.storage.root / "hybrid-test.toml"
    path.write_text(
        f'[storage]\nroot = "{cfg.storage.root}"\n'
        '[semantic]\nmodel = "fake-model"\ndimensions = 4\nbatch_size = 2\n'
        'min_score = 0.0\n',
        encoding="utf-8",
    )
    return str(path)


def _hybrid_service(cfg, store, monkeypatch) -> ArchiveService:
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    return ArchiveService(store, cfg)


# ------------------------------------------------------------- local timezone

def test_local_day_bounds_utc_plus_three_and_utc():
    tz = resolve_tz("Europe/Istanbul")
    start, end = local_day_bounds("2026-12-29", tz)
    assert start == "2026-12-28T21:00:00+00:00"
    assert end == "2026-12-29T20:59:59.999999+00:00"

    start, end = local_day_bounds("2026-12-29", resolve_tz("UTC"))
    assert start == "2026-12-29T00:00:00+00:00"
    assert end == "2026-12-29T23:59:59.999999+00:00"


def test_normalize_date_bound_variants():
    tz = resolve_tz("Europe/Istanbul")
    assert normalize_date_bound(None, tz) is None
    assert normalize_date_bound("  ", tz) is None

    start, end = local_day_bounds("2026-12-29", tz)
    assert normalize_date_bound("2026-12-29", tz) == start
    assert normalize_date_bound("2026-12-29", tz, end=True) == end

    # full ISO with offset/Z -> exact instant converted to UTC
    assert normalize_date_bound(
        "2026-12-29T05:30:00+02:00", tz) == "2026-12-29T03:30:00+00:00"
    assert normalize_date_bound(
        "2026-12-29T05:30:00Z", tz) == "2026-12-29T05:30:00+00:00"
    assert normalize_date_bound(
        "2026-12-29T05:30:00+02:00", tz, end=True) == "2026-12-29T03:30:00+00:00"

    # naive full ISO -> interpreted in the configured timezone
    assert normalize_date_bound(
        "2026-12-29T08:00:00", tz) == "2026-12-29T05:00:00+00:00"

    with pytest.raises(ValueError, match="invalid date filter"):
        normalize_date_bound("not-a-date", tz)
    with pytest.raises(ValueError, match="invalid date filter"):
        normalize_date_bound("2026-13-45", tz)


def test_resolve_tz_unknown_falls_back_to_utc():
    zone = resolve_tz("Mars/Olympus_Mons")
    dt = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC).astimezone(zone)
    assert dt.utcoffset() == timedelta(0)
    assert dt.isoformat() == "2026-12-29T12:00:00+00:00"


def test_service_date_filters_use_local_calendar_day(cfg, store):
    # Istanbul local day 2026-12-14 == UTC [2026-12-13T21:00Z .. 2026-12-14T20:59:59Z]
    _seed_text(store, "a", "merhaba a", "2026-12-13T21:30:00+00:00")  # 00:30 local 14th
    _seed_text(store, "b", "merhaba b", "2026-12-14T10:00:00+00:00")  # 13:00 local 14th
    _seed_text(store, "c", "merhaba c", "2026-12-14T21:30:00+00:00")  # 00:30 local 15th
    service = ArchiveService(store, cfg)

    ids = {r["msg_id"] for r in service.search(
        q="merhaba", date_from="2026-12-14", date_to="2026-12-14")["results"]}
    assert ids == {"a", "b"}

    # full ISO bounds stay exact instants
    ids = {r["msg_id"] for r in service.search(
        q="merhaba", date_from="2026-12-14T00:00:00+00:00")["results"]}
    assert ids == {"b", "c"}

    # naive full ISO bound -> interpreted in the local timezone
    ids = {r["msg_id"] for r in service.search(
        q="merhaba", date_from="2026-12-14T12:00:00")["results"]}
    assert ids == {"b", "c"}  # 12:00 local == 09:00Z -> b (10:00Z) and c (21:30Z)


def test_date_filters_follow_configured_timezone(cfg, store):
    _seed_text(store, "t1", "gun mesaji", "2026-12-14T14:30:00+00:00")
    _seed_text(store, "t2", "gun mesaji", "2026-12-14T15:30:00+00:00")

    cfg.timezone = "Asia/Tokyo"  # UTC+9: the 12-14 local day ends at 14:59:59Z
    service = ArchiveService(store, cfg)
    ids = {r["msg_id"] for r in service.search(
        q="gun", date_from="2026-12-14", date_to="2026-12-14")["results"]}
    assert ids == {"t1"}
    data = service.search(q="gun")
    assert data["results"][0]["sent_at_local"].endswith("+09:00")

    cfg.timezone = "Europe/Istanbul"  # UTC+3: both are inside the 12-14 local day
    service = ArchiveService(store, cfg)
    ids = {r["msg_id"] for r in service.search(
        q="gun", date_from="2026-12-14", date_to="2026-12-14")["results"]}
    assert ids == {"t1", "t2"}
    data = service.search(q="gun")
    assert data["results"][0]["sent_at_local"].endswith("+03:00")


def test_rows_carry_local_timestamp_fields(cfg, store):
    _seed(store)
    service = ArchiveService(store, cfg)
    data = service.search(q="Kedi")
    by_id = {r["msg_id"]: r for r in data["results"]}

    assert by_id["m5"]["sent_at"] == "2026-12-14T10:20:00+00:00"
    assert by_id["m5"]["sent_at_local"] == "2026-12-14T13:20:00+03:00"
    assert by_id["m5"]["received_at"].endswith("+00:00")
    assert by_id["m5"]["received_at_local"].endswith("+03:00")
    assert by_id["m4"]["deleted_at"].endswith("+00:00")
    assert by_id["m4"]["deleted_at_local"].endswith("+03:00")

    msg = service.get_message(by_id["m5"]["chat_id"], "m5")
    assert msg["sent_at_local"] == "2026-12-14T13:20:00+03:00"

    recent = service.recent(limit=5)
    assert all(r.get("sent_at_local") for r in recent["results"])


def test_to_local_iso_and_invalid_values():
    tz = resolve_tz("Europe/Istanbul")
    assert to_local_iso(None, tz) is None
    assert to_local_iso("", tz) is None
    assert to_local_iso("garbage", tz) is None
    assert to_local_iso("2026-12-14T10:00:00+00:00", tz) == "2026-12-14T13:00:00+03:00"


# ------------------------------------------------------------- hybrid search

def test_hybrid_search_fusion_order_and_metadata(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    service = _hybrid_service(cfg, store, monkeypatch)
    before = (store.count_messages(), store.count_deleted())

    data = service.hybrid_search("kedi")
    assert data["mode"] == "hybrid"
    assert data["query"] == "kedi"
    assert data["semantic_available"] is True
    assert data["semantic_error"] is None
    assert data["model"] == "fake-model"
    assert data["dimensions"] == 4
    assert data["indexed_messages"] == 5
    assert data["indexed_at"]
    assert data["fts_candidates"] == 2
    assert data["semantic_candidates"] == 5
    assert data["total"] == 5 and data["count"] == 5
    assert data["page"] == 1 and data["page_size"] == 50
    assert data["total_approximate"] is False
    assert all("raw_json" not in r and "media_path" not in r for r in data["results"])

    # Semantic ranking (identical vectors tie -> id desc): m5, m4, m1, then
    # the weak bias-only matches m3, m2. m1 appears only in the semantic list;
    # m4/m5 are in both and rank on top regardless of the bm25 order between
    # them (ties break by sent_at, where m5 is newer).
    assert [r["msg_id"] for r in data["results"]] == ["m5", "m4", "m1", "m3", "m2"]
    by_id = {r["msg_id"]: r for r in data["results"]}
    assert by_id["m1"]["fts_rank"] is None
    assert by_id["m1"]["semantic_rank"] == 3
    assert {by_id["m4"]["fts_rank"], by_id["m5"]["fts_rank"]} == {1, 2}
    assert by_id["m5"]["semantic_rank"] == 1
    assert by_id["m4"]["semantic_rank"] == 2
    assert by_id["m3"]["fts_rank"] is None and by_id["m3"]["semantic_rank"] == 4
    assert by_id["m2"]["fts_rank"] is None and by_id["m2"]["semantic_rank"] == 5
    assert by_id["m3"]["semantic_score"] < 0.1
    assert by_id["m2"]["semantic_score"] < 0.1
    assert by_id["m5"]["semantic_score"] == pytest.approx(1.0, abs=1e-6)

    def rrf(fr, sr):
        return (1 / (60 + fr) if fr is not None else 0.0) \
             + (1 / (60 + sr) if sr is not None else 0.0)

    scores = [r["hybrid_score"] for r in data["results"]]
    assert scores == sorted(scores, reverse=True)
    for r in data["results"]:
        assert r["hybrid_score"] == pytest.approx(
            rrf(r["fts_rank"], r["semantic_rank"]), abs=1e-6)

    # read-only: neither the main DB nor the index changed
    assert (store.count_messages(), store.count_deleted()) == before
    assert index_status(cfg)["indexed_messages"] == 5


def test_hybrid_search_filters_min_score_and_pagination(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    service = _hybrid_service(cfg, store, monkeypatch)

    # chat kind filter: only the dm message (FTS list is empty for it)
    data = service.hybrid_search("kedi", kind="dm")
    assert [r["msg_id"] for r in data["results"]] == ["m3"]
    assert data["results"][0]["fts_rank"] is None
    assert data["results"][0]["semantic_rank"] == 1
    assert data["fts_candidates"] == 0

    data = service.hybrid_search("kedi", deleted=True)
    assert [r["msg_id"] for r in data["results"]] == ["m4"]

    data = service.hybrid_search("kedi", msg_kind="image")
    assert [r["msg_id"] for r in data["results"]] == ["m5"]

    data = service.hybrid_search(
        "kedi", date_from="2026-12-15", date_to="2026-12-15")
    assert data["total"] == 0 and data["results"] == []

    # min_score applies to the semantic candidate list only
    data = service.hybrid_search("kedi", min_score=0.5)
    assert data["total"] == 3 and data["semantic_candidates"] == 3
    assert all(r["semantic_score"] >= 0.5 for r in data["results"])

    # pagination slices the fused list
    page2 = service.hybrid_search("kedi", page=2, page_size=2)
    assert page2["total"] == 5 and page2["count"] == 2
    assert [r["msg_id"] for r in page2["results"]] == ["m1", "m3"]
    assert page2["page"] == 2 and page2["page_size"] == 2


def test_hybrid_search_falls_back_without_semantic_index(cfg, store):
    _setup(cfg)
    _seed(store)
    service = ArchiveService(store, cfg)

    data = service.hybrid_search("kedi")
    assert data["mode"] == "hybrid"
    assert data["semantic_available"] is False
    assert "semantic-index" in data["semantic_error"]
    assert data["model"] == cfg.semantic.model
    assert data["dimensions"] == cfg.semantic.dimensions
    assert data["indexed_messages"] == 0
    assert data["indexed_at"] is None
    assert data["fts_candidates"] == 2
    assert data["semantic_candidates"] == 0
    assert data["total"] == 2
    assert {r["msg_id"] for r in data["results"]} == {"m4", "m5"}
    assert [r["fts_rank"] for r in data["results"]] == [1, 2]
    assert all(r["semantic_rank"] is None and r["semantic_score"] is None
               for r in data["results"])
    # the fallback must not create a semantic index file
    assert not cfg.storage.semantic_db_path.exists()

    with pytest.raises(ValueError, match="must not be empty"):
        service.hybrid_search("   ")


def test_hybrid_search_falls_back_when_semantic_disabled(cfg, store):
    _setup(cfg)
    _seed(store)
    cfg.semantic.enabled = False
    service = ArchiveService(store, cfg)
    data = service.hybrid_search("kedi")
    assert data["semantic_available"] is False
    assert {r["msg_id"] for r in data["results"]} == {"m4", "m5"}


def test_hybrid_search_fts_syntax_error_falls_back_to_like(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    _seed_text(store, "q1", 'bir " tirnak', "2026-12-14T10:30:00+00:00")
    build_index(store, cfg, engine=FakeEngine())
    service = _hybrid_service(cfg, store, monkeypatch)

    data = service.hybrid_search('"')  # a lone quote breaks FTS MATCH
    assert data["mode"] == "hybrid"
    top = data["results"][0]
    assert top["msg_id"] == "q1"
    assert top["fts_rank"] == 1


# ---------------------------------------------------------------------- CLI

def test_hybrid_cli_json_human_and_errors(cfg, store, capsys, monkeypatch):
    from wparchive import semantic as semantic_mod

    _setup(cfg)
    _seed(store)
    conf = _conf(cfg)
    monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    monkeypatch.setattr(semantic_mod, "EmbeddingEngine", FakeEngine)

    assert main(["-c", conf, "semantic-index", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["indexed"] == 5

    assert main(["-c", conf, "search", "kedi", "--hybrid", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "hybrid" and data["semantic_available"] is True
    assert data["fts_candidates"] == 2 and data["semantic_candidates"] == 5
    assert data["total"] == 5
    assert {"m1", "m4", "m5"} == {r["msg_id"] for r in data["results"][:3]}
    assert "hybrid_score" in data["results"][0]
    assert "fts_rank" in data["results"][0] and "semantic_rank" in data["results"][0]
    assert data["results"][0]["sent_at_local"].endswith("+03:00")

    assert main(["-c", conf, "search", "kedi", "--hybrid"]) == 0
    out = capsys.readouterr().out
    assert "hibrit" in out and "rrf" in out and "anlamsal #" in out

    assert main(["-c", conf, "search", "kedi", "--hybrid",
                 "--min-score", "0.5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 3

    # --semantic and --hybrid are mutually exclusive
    with pytest.raises(SystemExit):
        main(["-c", conf, "search", "kedi", "--hybrid", "--semantic"])

    # empty query -> rc 1 with a message on stderr
    assert main(["-c", conf, "search", "--hybrid"]) == 1
    assert "must not be empty" in capsys.readouterr().err

    # missing index -> graceful fallback, rc 0, full-text-only results
    cfg.storage.semantic_db_path.unlink()
    assert main(["-c", conf, "search", "kedi", "--hybrid", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["semantic_available"] is False
    assert data["semantic_candidates"] == 0
    assert data["total"] == 2

    assert main(["-c", conf, "search", "kedi", "--hybrid"]) == 0
    assert "anlamsal indeks yok" in capsys.readouterr().out


# ---------------------------------------------------------------------- MCP

def test_hybrid_mcp_tool_filters_and_readonly(cfg, store, monkeypatch):
    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    service = _hybrid_service(cfg, store, monkeypatch)
    server = create_mcp_server(store, cfg)
    before = (store.count_messages(), store.count_chats(), store.count_deleted())

    result = asyncio.run(server.call_tool(
        "wparchive_hybrid_search", {"q": "kedi", "kind": "group"}))
    assert not result.is_error
    data = result.structured_content
    assert data["mode"] == "hybrid"
    assert data["semantic_available"] is True
    assert data["total"] == 4  # m1, m2, m4, m5 in the group; m3 is a dm
    assert {r["msg_id"] for r in data["results"]} == {"m1", "m2", "m4", "m5"}
    assert "sent_at_local" in data["results"][0]
    assert all("raw_json" not in r for r in data["results"])

    with pytest.raises(ToolError, match="must not be empty"):
        asyncio.run(server.call_tool("wparchive_hybrid_search", {"q": "  "}))

    assert (store.count_messages(), store.count_chats(), store.count_deleted()) == before


def test_hybrid_mcp_fallback_when_index_missing(cfg, store):
    _setup(cfg)
    _seed(store)
    server = create_mcp_server(store, cfg)
    result = asyncio.run(server.call_tool("wparchive_hybrid_search", {"q": "kedi"}))
    assert not result.is_error
    data = result.structured_content
    assert data["semantic_available"] is False
    assert "semantic-index" in data["semantic_error"]
    assert data["total"] == 2
    assert all(r["semantic_rank"] is None for r in data["results"])


# ---------------------------------------------------------------------- Web

def test_hybrid_web_html_and_json(cfg, store, monkeypatch):
    from fastapi.testclient import TestClient
    from wparchive.web import create_app

    _setup(cfg)
    _seed(store)
    build_index(store, cfg, engine=FakeEngine())
    _hybrid_service(cfg, store, monkeypatch)
    client = TestClient(create_app(store, cfg))

    r = client.get("/search", params={"q": "kedi", "mode": "hybrid"})
    assert r.status_code == 200
    data = r.json()
    assert data["mode"] == "hybrid" and data["semantic_available"] is True
    assert data["total"] == 5
    assert data["results"][0]["msg_id"] == "m5"
    assert {"m1", "m4", "m5"} <= {r["msg_id"] for r in data["results"]}
    assert "hybrid_score" in data["results"][0]
    assert data["results"][0]["sent_at_local"].endswith("+03:00")

    r = client.get("/", params={"q": "kedi", "mode": "hybrid"})
    assert r.status_code == 200
    assert "hibrit" in r.text and "Evcil hayvanım" in r.text
    assert 'value="hybrid" selected' in r.text

    r = client.get("/search", params={"q": "kedi", "mode": "hybrid",
                                      "min_score": 0.5})
    assert r.json()["total"] == 3

    # empty query -> 400
    assert client.get("/search", params={"mode": "hybrid"}).status_code == 400

    # missing index -> HTML fallback note, JSON fallback metadata
    cfg.storage.semantic_db_path.unlink()
    r = client.get("/", params={"q": "kedi", "mode": "hybrid"})
    assert r.status_code == 200
    assert "anlamsal indeks yok" in r.text
    assert "Kedi gizli notu" in r.text
    r = client.get("/search", params={"q": "kedi", "mode": "hybrid"})
    assert r.status_code == 200
    assert r.json()["semantic_available"] is False
