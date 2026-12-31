"""Tests for wparchive.ask: deterministic, LLM-free extractive QA.

Covers question parsing (Turkish/English dates, keywords, question types),
retrieval dispatch (hybrid/FTS, media text, tasks, recent-window), fallbacks
(no semantic index, empty window, empty task list), evidence/citation shape
with local timestamps, evidence clamping and read-only guarantees.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from PIL import Image

from wparchive import normalize as nz
from wparchive import service as service_mod
from wparchive.ask import ask, parse_question
from wparchive.extract import ExtractConfig, run_extraction
from wparchive.service import ArchiveLookupError, ArchiveService, ArchiveValueError
from wparchive.tasks import add_task

# Fixed "now": 2026-12-31 09:00Z == 12:00 Europe/Istanbul (+03:00, no DST).
NOW = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)


class FakeEngine:
    """Deterministic 4d bag-of-keywords embedder (same scheme as test_semantic)."""

    def __init__(self, cfg=None, logger=None):
        self.cfg = cfg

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


def _msg(store, msg_id, *, chat_jid="1203630001@g.us", chat_name="Aile",
         sender="1@s.whatsapp.net", sender_name="Ali", sent_at, kind="text",
         text=None, caption=None):
    return store.store_message(nz.normalize_message({
        "msg_id": msg_id, "chat_jid": chat_jid, "chat_name": chat_name,
        "sender_jid": f"{sender}@s.whatsapp.net" if "@" not in sender else sender,
        "sender_name": sender_name, "sent_at": sent_at, "kind": kind,
        "text": text, "caption": caption,
    }))


def _seed_kedi(store):
    """Two kedi messages, one outside the 'bu hafta' window of NOW."""
    _msg(store, "k1", sent_at="2026-12-29T10:00:00+00:00",
         text="Kedi veterinere götürüldü")
    _msg(store, "k2", sent_at="2026-12-14T10:00:00+00:00",
         text="Kedi yemeğini bitirdi")
    _msg(store, "x1", sent_at="2026-12-29T11:00:00+00:00",
         text="Araba tamir oldu")


def _service(cfg, store, monkeypatch=None) -> ArchiveService:
    if monkeypatch is not None:
        monkeypatch.setattr(service_mod, "EmbeddingEngine", FakeEngine)
    return ArchiveService(store, cfg)


def _seed_image_media(store, cfg, sha="a" * 64) -> None:
    path = cfg.storage.media_dir / "ab" / f"{sha}.png"
    buf_path = cfg.storage.tmp_dir / "seed.png"
    Image.new("RGB", (90, 60), (10, 100, 10)).save(buf_path, format="PNG")
    data = buf_path.read_bytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    store.upsert_media({
        "sha256": sha, "path": str(path), "mime": "image/png",
        "orig_size": len(data), "stored_size": len(data), "compressed": 0,
        "width": 90, "height": 60,
    })


def _seed_extraction(cfg, sha="a" * 64, text="2. sınav ikinci senaryo tablosu"):
    binary = cfg.storage.root / "fake-tess"
    binary.write_text(f"#!/bin/sh\necho '{text}'\n")
    binary.chmod(0o755)
    stats = run_extraction(
        main_db_path=cfg.storage.db_path, storage=cfg.storage,
        extract_db_path=cfg.storage.extract_db_path,
        config=ExtractConfig(tesseract=str(binary), ocr_langs="eng"),
        shas=[sha],
    )
    assert stats["ok"] == 1, stats


# --------------------------------------------------------------- date parsing

def test_relative_dates_tr_and_en(cfg, store):
    svc = _service(cfg, store)
    cases = {
        "bugün": ("2026-12-31", "2026-12-31"),
        "dün": ("2026-12-30", "2026-12-30"),
        "yarın": ("2027-01-01", "2027-01-01"),
        "evvelsi gün": ("2026-12-29", "2026-12-29"),
        "today": ("2026-12-31", "2026-12-31"),
        "yesterday": ("2026-12-30", "2026-12-30"),
    }
    for question, (d_from, d_to) in cases.items():
        data = ask(svc, question, now=NOW)
        assert data["interpretation"]["date"]["from"] == d_from, question
        assert data["interpretation"]["date"]["to"] == d_to, question


def test_week_and_month_ranges(cfg, store):
    svc = _service(cfg, store)
    cases = {
        "bu hafta": ("2026-12-28", "2027-01-03"),
        "geçen hafta": ("2026-12-21", "2026-12-27"),
        "gelecek hafta": ("2027-01-04", "2027-01-10"),
        "bu ay": ("2026-12-01", "2026-12-31"),
        "geçen ay": ("2026-11-01", "2026-11-30"),
        "last week": ("2026-12-21", "2026-12-27"),
    }
    for question, (d_from, d_to) in cases.items():
        data = ask(svc, question, now=NOW)
        date_info = data["interpretation"]["date"]
        assert (date_info["from"], date_info["to"]) == (d_from, d_to), question
        # local day bounds converted to UTC instants
        assert date_info["date_from_utc"].endswith("+00:00")
        assert date_info["tz"] == cfg.timezone


def test_n_unit_date_expressions_with_month_clamp(cfg, store):
    svc = _service(cfg, store)
    assert ask(svc, "3 gün önce", now=NOW)[
        "interpretation"]["date"]["from"] == "2026-12-28"
    assert ask(svc, "2 hafta önce", now=NOW)[
        "interpretation"]["date"]["from"] == "2026-12-17"
    # Dec 31 minus one month -> Nov 30 (day clamped, no crash)
    data = ask(svc, "1 ay önce", now=NOW)["interpretation"]["date"]
    assert (data["from"], data["to"]) == ("2026-11-30", "2026-11-30")
    assert ask(svc, "5 days ago", now=NOW)[
        "interpretation"]["date"]["from"] == "2026-12-26"
    assert ask(svc, "3 gün sonra", now=NOW)[
        "interpretation"]["date"]["from"] == "2027-01-03"


def test_absolute_date_expressions(cfg, store):
    svc = _service(cfg, store)
    for question in ("2026-12-14", "14.12.2026", "14 aralık 2026"):
        data = ask(svc, question, now=NOW)
        date_info = data["interpretation"]["date"]
        assert (date_info["from"], date_info["to"]) == ("2026-12-14",) * 2
        assert date_info["label"]
    # no year: most recent past occurrence (this year, unless in the future)
    assert ask(svc, "14.12", now=NOW)[
        "interpretation"]["date"]["from"] == "2026-12-14"
    assert ask(svc, "15 ocak", now=NOW)[
        "interpretation"]["date"]["from"] == "2026-01-15"
    # invalid numbers stay keywords, no crash (dots split into tokens)
    data = ask(svc, "32.13.2026 notu", now=NOW)
    assert data["interpretation"]["date"] is None
    assert "2026" in data["interpretation"]["keywords"]


def test_parse_question_shapes_and_types():
    p = parse_question("dünkü kedi fotoğrafında ne yazıyor", now=NOW)
    assert p["question_type"] == "media"
    assert p["keywords"] == ["kedi"]
    assert p["date"] == {"label": "dünkü", "from": "2026-12-30",
                         "to": "2026-12-30"}
    assert p["msg_kind"] == ["image"]
    assert p["media_hint"] and p["ocr_hint"]

    p = parse_question("toplantı ne zaman yapıldı", now=NOW)
    assert p["question_type"] == "when"
    assert p["keywords"] == ["toplantı", "yapıldı"]

    p = parse_question("yarın görevlerim neler", now=NOW)
    assert p["question_type"] == "task"
    assert p["task_hint"] is True
    assert p["keywords"] == []
    assert p["date"]["label"] == "yarın"

    assert parse_question("kim gönderdi", now=NOW)["question_type"] == "who"
    assert parse_question("bu hafta kaç kedi mesajı var",
                          now=NOW)["question_type"] == "count"

    with pytest.raises(ValueError, match="must not be empty"):
        parse_question("  ", now=NOW)


# ------------------------------------------------------------- errors

def test_ask_rejects_empty_question(cfg, store):
    svc = _service(cfg, store)
    with pytest.raises(ArchiveValueError, match="must not be empty"):
        ask(svc, "")
    with pytest.raises(ArchiveValueError, match="must not be empty"):
        ask(svc, "   ")


def test_ask_rejects_question_without_keywords_or_date(cfg, store):
    svc = _service(cfg, store)
    with pytest.raises(ValueError, match="could not extract any searchable"):
        ask(svc, "ne var", now=NOW)


# ------------------------------------------------------------- retrieval

def test_ask_hybrid_with_semantic_index(cfg, store, monkeypatch):
    from wparchive.semantic import build_index

    cfg.semantic.model = "fake-model"
    cfg.semantic.dimensions = 4
    cfg.semantic.batch_size = 2
    cfg.semantic.min_score = 0.0
    _seed_kedi(store)
    build_index(store, cfg, engine=FakeEngine())
    svc = _service(cfg, store, monkeypatch)

    data = ask(svc, "kedi ne durumda", now=NOW)
    assert data["mode"] == "hybrid"
    assert data["semantic_available"] is True
    assert data["interpretation"]["keywords"] == ["kedi", "durumda"]
    ids = [c["msg_id"] for c in data["evidence"]]
    # weak bias-only semantic matches (x1) may trail the true hits
    assert {"k1", "k2"} <= set(ids)
    assert set(ids[:2]) <= {"k1", "k2"}
    assert "kedi" in data["answer"].lower()
    top = data["evidence"][0]
    assert top["type"] == "message" and top["source"] == "hybrid_search"
    assert top["score"] is not None


def test_ask_falls_back_to_fts_without_semantic_index(cfg, store):
    _seed_kedi(store)
    svc = _service(cfg, store)

    data = ask(svc, "kedi ne durumda", now=NOW)
    assert data["mode"] == "hybrid"
    assert data["semantic_available"] is False
    assert {c["msg_id"] for c in data["evidence"]} == {"k1", "k2"}
    # read-only: the fallback must not create a semantic index
    assert not cfg.storage.semantic_db_path.exists()


def test_ask_date_window_narrows_results(cfg, store):
    _seed_kedi(store)
    svc = _service(cfg, store)

    data = ask(svc, "bu hafta kedi", now=NOW)
    date_info = data["interpretation"]["date"]
    assert (date_info["from"], date_info["to"]) == ("2026-12-28", "2027-01-03")
    assert date_info["date_from_utc"] == "2026-12-27T21:00:00+00:00"
    assert date_info["date_to_utc"] == "2027-01-03T20:59:59.999999+00:00"
    assert [c["msg_id"] for c in data["evidence"]] == ["k1"]


def test_ask_retries_without_empty_date_window(cfg, store):
    _seed_kedi(store)  # x1 (12-29) lies outside the 'geçen hafta' window
    svc = _service(cfg, store)

    data = ask(svc, "geçen hafta araba", now=NOW)
    assert [c["msg_id"] for c in data["evidence"]] == ["x1"]
    assert any("relaxed" in n for n in data["notes"])


def test_ask_recent_mode_for_pure_date_question(cfg, store):
    _msg(store, "d1", sent_at="2026-12-30T11:00:00+00:00", text="Akşam buluşma")
    _msg(store, "d2", sent_at="2026-12-14T11:00:00+00:00", text="Eski mesaj")
    svc = _service(cfg, store)

    data = ask(svc, "dün", now=NOW)
    assert data["mode"] == "recent"
    assert [c["msg_id"] for c in data["evidence"]] == ["d1"]
    date_info = data["interpretation"]["date"]
    assert date_info["date_from_utc"] == "2026-12-29T21:00:00+00:00"
    assert date_info["date_to_utc"] == "2026-12-30T20:59:59.999999+00:00"
    assert "Akşam buluşma" in data["answer"]


# ------------------------------------------------------------- chat filters

def test_ask_detects_chat_name_from_question(cfg, store):
    _msg(store, "k1", sent_at="2026-12-29T10:00:00+00:00", text="Kedi mesajı")
    _msg(store, "i1", chat_jid="1203699002@g.us", chat_name="İş",
         sent_at="2026-12-29T10:00:00+00:00", text="Kedi mesajı iş")
    svc = _service(cfg, store)

    data = ask(svc, "Aile sohbetinde kedi ne zaman geçti", now=NOW)
    chat_info = data["interpretation"]["chat"]
    assert chat_info and chat_info["name"] == "Aile"
    assert chat_info["matched_from_question"] is True
    assert chat_info["id"] == 1
    assert {c["chat_id"] for c in data["evidence"]} == {1}
    assert data["interpretation"]["keywords"] == ["kedi"]


def test_ask_explicit_chat_filter_and_unknown_chat_error(cfg, store):
    _msg(store, "k1", sent_at="2026-12-29T10:00:00+00:00", text="Kedi mesajı")
    _msg(store, "i1", chat_jid="1203699002@g.us", chat_name="İş",
         sent_at="2026-12-29T10:00:00+00:00", text="Kedi mesajı iş")
    svc = _service(cfg, store)

    data = ask(svc, "kedi", chat="Aile", now=NOW)
    assert data["interpretation"]["chat"]["matched_from_question"] is False
    assert {c["chat_id"] for c in data["evidence"]} == {1}

    with pytest.raises(LookupError, match="not found"):
        ask(svc, "kedi", chat="Boyle Bir Sohbet Yok", now=NOW)


def test_ask_deleted_messages_excluded_by_default(cfg, store):
    _seed_kedi(store)
    _msg(store, "k9", sent_at="2026-12-29T12:00:00+00:00", text="Kedi gizli notu")
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "k9", "chat_jid": "1203630001@g.us"}))
    svc = _service(cfg, store)

    data = ask(svc, "kedi", now=NOW)
    assert "k9" not in {c["msg_id"] for c in data["evidence"]}

    data = ask(svc, "kedi", now=NOW, include_deleted=True)
    assert "k9" in {c["msg_id"] for c in data["evidence"]}


def test_ask_msg_kind_param_overrides_and_filters(cfg, store):
    _seed_kedi(store)
    _msg(store, "p1", sent_at="2026-12-29T09:00:00+00:00", kind="image",
         caption="Kedi fotoğrafı")
    svc = _service(cfg, store)

    data = ask(svc, "kedi", msg_kind="image", now=NOW)
    assert data["interpretation"]["msg_kind"] == ["image"]
    assert [c["msg_id"] for c in data["evidence"]] == ["p1"]


# ------------------------------------------------------------- media / OCR

def test_ask_media_ocr_question_uses_media_text(cfg, store):
    _seed_image_media(store, cfg)
    _seed_extraction(cfg, sha="a" * 64)
    _msg(store, "m1", sent_at="2026-12-29T10:00:00+00:00", kind="image",
         caption="toplantı fotoğrafı")
    store.set_media_sha256(1, "m1", "a" * 64)
    svc = _service(cfg, store)

    data = ask(svc, "fotoğrafta hangi sınav yazıyor", now=NOW)
    assert data["mode"] == "media_text"
    assert data["interpretation"]["keywords"] == ["sınav"]
    assert data["counts"]["total_matches"] == 1
    top = data["evidence"][0]
    assert top["type"] == "media"
    assert top["sha256"] == "a" * 64
    assert top["msg_id"] == "m1"
    assert top["chat_name"] == "Aile"
    assert top["sent_at_local"].endswith("+03:00")
    assert "ocr" in top["match_sources"]
    assert "sınav" in data["answer"].lower()


def test_ask_media_word_falls_back_to_message_search(cfg, store):
    _seed_kedi(store)
    _msg(store, "v1", sent_at="2026-12-29T09:00:00+00:00", kind="video",
         caption="Kedi kaydı")
    svc = _service(cfg, store)

    data = ask(svc, "videoda kedi var mı", now=NOW)
    assert data["interpretation"]["msg_kind"] == ["video"]
    assert data["evidence"], "video caption match expected"
    assert data["evidence"][0]["msg_id"] == "v1"
    assert data["evidence"][0]["kind"] == "video"
    assert data["mode"] in ("hybrid", "fts")


def test_ask_media_word_without_keywords_lists_recent_media(cfg, store):
    _msg(store, "p1", sent_at="2026-12-31T09:00:00+00:00", kind="image",
         caption="Manzara")
    _msg(store, "t1", sent_at="2026-12-31T10:00:00+00:00", text="Düz metin")
    svc = _service(cfg, store)

    data = ask(svc, "bugünkü fotoğraflar", now=NOW)
    assert data["mode"] == "recent"
    assert [c["msg_id"] for c in data["evidence"]] == ["p1"]
    assert data["interpretation"]["msg_kind"] == ["image"]


# ------------------------------------------------------------- tasks

def test_ask_task_question_with_week_window(cfg, store):
    tasks = cfg.storage.tasks_db_path
    add_task(tasks, "Fatura öde", due_date="2026-12-31")
    add_task(tasks, "Uzak sınav hazırlığı", due_date="2027-01-20")
    svc = _service(cfg, store)

    data = ask(svc, "bu hafta hangi görevler var", now=NOW)
    assert data["mode"] == "tasks"
    assert data["interpretation"]["task_hint"] is True
    assert len(data["evidence"]) == 1
    top = data["evidence"][0]
    assert top["type"] == "task" and top["title"] == "Fatura öde"
    assert top["due_date"] == "2026-12-31"
    assert top["status"] == "pending"
    assert top["source"] == "list_tasks"
    assert "Fatura öde" in data["answer"]


def test_ask_task_all_statuses_and_message_fallback(cfg, store):
    _seed_kedi(store)
    svc = _service(cfg, store)  # no tasks DB built at all

    data = ask(svc, "tüm görevler kedi", now=NOW)
    assert any("task list is not built" in n for n in data["notes"])
    assert data["evidence"], "should fall back to message search"
    assert data["evidence"][0]["type"] == "message"
    assert data["mode"] in ("hybrid", "fts")


def test_ask_task_listing_without_keywords_is_graceful(cfg, store):
    svc = _service(cfg, store)
    data = ask(svc, "görevler", now=NOW)
    assert data["mode"] == "tasks"
    assert data["evidence"] == []
    assert data["counts"]["total_matches"] == 0
    assert "No matching records" in data["answer"]


# ------------------------------------------------------------- evidence/limits

def test_ask_evidence_limit_clamped_with_note(cfg, store):
    for i in range(3):
        _msg(store, f"k{i}", sent_at=f"2026-12-29T1{i}:00:00+00:00",
             text=f"Kedi mesaj {i}")
    svc = _service(cfg, store)

    data = ask(svc, "kedi", max_evidence=2, now=NOW)
    assert len(data["evidence"]) == 2
    assert data["counts"]["evidence_limit"] == 2
    assert "(showing top 2)" in data["answer"]

    data = ask(svc, "kedi", max_evidence=0, now=NOW)
    assert len(data["evidence"]) == 1
    assert data["counts"]["evidence_limit"] == 1
    assert any("clamped" in n for n in data["notes"])

    data = ask(svc, "kedi", max_evidence=99, now=NOW)
    assert len(data["evidence"]) == 3
    assert data["counts"]["evidence_limit"] == 20
    assert any("clamped" in n for n in data["notes"])

    with pytest.raises(ValueError, match="invalid max_evidence"):
        ask(svc, "kedi", max_evidence="many", now=NOW)


def test_ask_citations_shape_and_local_timestamps(cfg, store):
    _seed_kedi(store)
    svc = _service(cfg, store)

    data = ask(svc, "kedi", now=NOW)
    top = data["evidence"][0]
    for field in ("type", "chat_id", "msg_id", "chat_name", "chat_kind",
                  "sender_name", "sender_jid", "sent_at", "sent_at_local",
                  "kind", "text", "caption", "media_sha256", "score",
                  "source"):
        assert field in top, field
    assert top["sent_at"].endswith("+00:00")
    assert top["sent_at_local"].endswith("+03:00")
    assert top["chat_kind"] == "group"
    assert json.dumps(data, ensure_ascii=False)  # JSON-friendly overall


def test_ask_zero_results_is_graceful(cfg, store):
    _seed_kedi(store)
    svc = _service(cfg, store)

    data = ask(svc, "zxqj wvqt", now=NOW)
    assert data["evidence"] == []
    assert data["counts"]["total_matches"] == 0
    assert data["counts"]["methods_attempted"] >= 2  # hybrid + media text
    assert "No matching records" in data["answer"]
    assert data["mode"] == "hybrid"


# ------------------------------------------------------------- read-only

def test_ask_never_writes_to_the_archive(cfg, store):
    _seed_kedi(store)
    svc = _service(cfg, store)
    before = (store.count_messages(), store.count_chats(),
              store.count_deleted())

    for question in ("kedi", "bu hafta kedi", "dün", "görevler", "kedi zzz"):
        ask(svc, question, now=NOW)

    assert (store.count_messages(), store.count_chats(),
            store.count_deleted()) == before
    assert not cfg.storage.semantic_db_path.exists()
    assert not cfg.storage.extract_db_path.exists()
    assert not cfg.storage.tasks_db_path.exists()
