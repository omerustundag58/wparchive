"""Tests for wparchive.briefings: Turkish daily/weekly briefings.

Offline: temp Store/Config, no network, no LLM.  The main archive DB must
never be written; only the optional briefings sidecar is.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wparchive import normalize as nz
from wparchive.briefings import (
    build_briefing,
    load_briefings,
    render_briefing_text,
    save_briefing,
)
from wparchive.config import ensure_dirs, load_config
from wparchive.service import ArchiveService
from wparchive.store import Store

DAY = "2026-12-29"  # Tuesday, Europe/Istanbul (UTC+3 fixed)


def make_service(tmp_path: Path, *, semantic_enabled: bool = False):
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text(
        f'[storage]\nroot = "{tmp_path / "root"}"\n'
        f"[semantic]\nenabled = {'true' if semantic_enabled else 'false'}\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    ensure_dirs(cfg)
    store = Store(cfg.storage.db_path)
    return ArchiveService(store, cfg), cfg, store


def add_msg(store, msg_id, chat_jid, chat_name, sent_at, *,
            sender_jid="905001112233@s.whatsapp.net", sender_name="Ali",
            kind="text", text=None, caption=None):
    return store.store_message(nz.normalize_message({
        "msg_id": msg_id, "chat_jid": chat_jid, "chat_name": chat_name,
        "sender_jid": sender_jid, "sender_name": sender_name,
        "sent_at": sent_at, "kind": kind, "text": text, "caption": caption,
    }))


def seed(store, cfg):
    """Archive across the 2026-12-29 local day boundary (TR = UTC+3)."""
    sha = "a" * 64
    img = cfg.storage.media_dir / "ab" / f"{sha}.webp"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"fake-image")
    store.upsert_media({"sha256": sha, "path": str(img), "mime": "image/webp",
                        "orig_size": 10, "stored_size": 10, "compressed": 0})

    chat1 = "1234-5678@g.us"
    dm = "905001112233@s.whatsapp.net"
    # m1: 20:59 UTC = 23:59 local Dec 28 -> outside the Dec 29 daily, inside week
    add_msg(store, "m1", chat1, "Arkadaslar", "2026-12-28T20:59:00+00:00",
            text="dun mesaj")
    # m2: exactly local midnight Dec 29 -> first in-range row
    add_msg(store, "m2", chat1, "Arkadaslar", "2026-12-28T21:00:00+00:00",
            text="gunaydin")
    add_msg(store, "m3", chat1, "Arkadaslar", "2026-12-29T09:00:00+00:00",
            sender_name="Ayşe", text="sınav ne zaman")
    row_m4 = add_msg(store, "m4", chat1, "Arkadaslar", "2026-12-29T10:00:00+00:00",
                     sender_name="Ayşe", kind="image", caption="foto")
    chat1_id = store.get_chat_by_jid(chat1)["id"]
    store.set_media_sha256(int(chat1_id), "m4", sha)
    # reaction rows are excluded from digests
    add_msg(store, "m5", chat1, "Arkadaslar", "2026-12-29T10:05:00+00:00",
            kind="reaction", text="👍")
    # deleted content is kept and counted
    row_m6 = add_msg(store, "m6", chat1, "Arkadaslar", "2026-12-29T11:00:00+00:00",
                     text="silinecek")
    store.apply_deletion(nz.normalize_deletion({"msg_id": "m6", "chat_jid": chat1}))
    # m7: 20:59:59 UTC = 23:59:59 local -> last in-range row
    add_msg(store, "m7", chat1, "Arkadaslar", "2026-12-29T20:59:59+00:00",
            text="iyi geceler")
    # m8: 21:00 UTC = local midnight Dec 30 -> outside the daily again
    add_msg(store, "m8", chat1, "Arkadaslar", "2026-12-29T21:00:00+00:00",
            text="ertesi gun")
    add_msg(store, "m9", dm, "Ali", "2026-12-29T12:00:00+00:00", text="dm mesaj")
    # next ISO week (Sun 2027-01-03) -> weekly only when the anchor is Dec 29..?
    add_msg(store, "m10", chat1, "Arkadaslar", "2027-01-03T12:00:00+00:00",
            sender_name="Ayşe", text="yeni hafta")


def make_tasks(cfg):
    """Task sidecar with one task per bucket (due / overdue / new / undated)."""
    tasks_db = cfg.storage.tasks_db_path
    from wparchive.tasks import add_task

    add_task(tasks_db, "sınav görevi", due_date=DAY)
    add_task(tasks_db, "gecikmiş görev", due_date="2026-12-20")
    add_task(tasks_db, "yeni görev", due_date="2027-01-05",
             now=datetime(2026, 12, 29, 12, 0, tzinfo=UTC))
    add_task(tasks_db, "tarihsiz görev")


def db_fingerprint(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()# ---------------------------------------------------------------------- daily

def test_daily_fields_and_local_bounds(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = build_briefing(svc, "daily", date=DAY)

    assert data["period"] == "daily"
    assert data["date"] == DAY
    assert data["timezone"] == "Europe/Istanbul"
    rng = data["range"]
    assert rng["days"] == 1
    assert rng["local_date_from"] == rng["local_date_to"] == DAY
    # local midnight Dec 29 = 21:00 UTC Dec 28
    assert rng["date_from"] == "2026-12-28T21:00:00+00:00"
    assert rng["date_to"] == "2026-12-29T20:59:59.999999+00:00"
    assert rng["local_from"].startswith("2026-12-29T00:00:00+03:00")

    msgs = data["messages"]
    # m2, m3, m4, m6(deleted), m7, m9 (m1/m8 outside; m5 reaction excluded)
    assert msgs["total"] == 6
    assert msgs["deleted"] == 1
    assert msgs["chats_active"] == 2
    assert msgs["senders_active"] == 2
    assert msgs["truncated"] is False

    by_chat = {c["chat"]: c for c in data["chats"]}
    assert by_chat["Arkadaslar"]["count"] == 5
    assert by_chat["Ali"]["count"] == 1
    assert data["senders"][0]["sender"] == "Ali"
    assert data["senders"][0]["count"] == 4
    assert data["media"]["total"] == 1
    assert data["media"]["image"] == 1
    store.close()


def test_daily_day_boundaries_are_inclusive(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    # Only boundary messages: local 00:00 and local 23:59:59 of Dec 29
    add_msg(store, "b1", "1@g.us", "C", "2026-12-28T21:00:00+00:00", text="start")
    add_msg(store, "b2", "1@g.us", "C", "2026-12-29T20:59:59+00:00", text="end")
    add_msg(store, "b3", "1@g.us", "C", "2026-12-28T20:59:59+00:00", text="before")
    add_msg(store, "b4", "1@g.us", "C", "2026-12-29T21:00:00+00:00", text="after")
    data = build_briefing(svc, "daily", date=DAY)
    assert data["messages"]["total"] == 2
    chats = data["chats"]
    assert chats and chats[0]["first_at_local"].startswith("29.12.2026 00:00")
    assert chats[0]["last_at_local"].startswith("29.12.2026 23:59")
    store.close()


# --------------------------------------------------------------------- weekly

def test_weekly_iso_week_bounds_and_counts(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = build_briefing(svc, "weekly", date="2026-12-30")  # Wednesday

    rng = data["range"]
    assert rng["days"] == 7
    assert rng["local_date_from"] == "2026-12-28"  # Monday
    assert rng["local_date_to"] == "2027-01-03"    # Sunday
    assert "Aralık" in rng["label"] and "Ocak" in rng["label"]

    # daily window + m1 (Mon local) + m8 (Wed local) + m10 (Sun local)
    assert data["messages"]["total"] == 9
    by_chat = {c["chat"]: c for c in data["chats"]}
    assert by_chat["Arkadaslar"]["count"] == 8
    assert by_chat["Ali"]["count"] == 1
    store.close()


def test_invalid_period_and_date_raise(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    with pytest.raises(ValueError):
        build_briefing(svc, "monthly")
    with pytest.raises(ValueError):
        build_briefing(svc, "daily", date="31/12/2026")
    store.close()


# ------------------------------------------------------------------ timezone

def test_timezone_override_changes_bounds_and_day(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    add_msg(store, "t1", "1@g.us", "C", "2026-12-29T23:30:00+00:00", text="x")
    tr = build_briefing(svc, "daily", date=DAY)
    utc = build_briefing(svc, "daily", date=DAY, timezone="UTC")
    # 23:30 UTC is still Dec 29 in Istanbul but Dec 29 23:30 UTC day too; the
    # Istanbul day ends at 20:59:59 UTC, so the message belongs to Dec 30 local
    assert tr["messages"]["total"] == 0
    assert utc["messages"]["total"] == 1
    assert utc["timezone"] == "UTC"
    assert utc["range"]["local_from"].startswith("2026-12-29T00:00:00+00:00")
    store.close()


# ---------------------------------------------------------------------- tasks

def test_daily_includes_tasks_due_overdue_new(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    make_tasks(cfg)
    data = build_briefing(svc, "daily", date=DAY)
    tasks = data["tasks"]
    assert tasks["built"] is True
    assert [t["title"] for t in tasks["due"]] == ["sınav görevi"]
    assert tasks["due"][0]["due_date"] == DAY
    assert tasks["due"][0]["chat"] is None  # manual task
    assert [t["title"] for t in tasks["overdue"]] == ["gecikmiş görev"]
    assert tasks["overdue"][0]["overdue"] is True
    assert [t["title"] for t in tasks["new"]] == ["yeni görev"]
    assert tasks["undated_count"] == 1
    assert tasks["stats"]["pending"] == 4
    store.close()


def test_briefing_without_task_sidecar_is_graceful(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = build_briefing(svc, "daily", date=DAY)
    assert data["tasks"]["built"] is False
    assert data["tasks"]["due"] == []
    assert any("Görev veritabanı" in w for w in data["warnings"])
    text = render_briefing_text(data)
    assert "Görevler: veritabanı yok" in text
    store.close()


# ------------------------------------------------- extraction / semantic warn

def test_extraction_warning_when_media_not_extracted(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    seed(store, _cfg)  # m4 has media; no extract sidecar was built
    data = build_briefing(svc, "daily", date=DAY)
    assert any("çıkarılmamış" in w for w in data["warnings"])
    assert data["extraction"]["built"] is False
    store.close()


def test_no_semantic_warning_when_disabled(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    seed(store, _cfg)
    data = build_briefing(svc, "weekly", date="2026-12-30")
    assert data["semantic"]["enabled"] is False
    assert not any("Semantik" in w for w in data["warnings"])
    store.close()


def test_semantic_missing_index_warning(tmp_path):
    svc, _cfg, store = make_service(tmp_path, semantic_enabled=True)
    seed(store, _cfg)
    data = build_briefing(svc, "daily", date=DAY)
    assert data["semantic"]["enabled"] is True
    assert data["semantic"]["built"] is False
    assert any("Semantik indeks yok" in w for w in data["warnings"])
    store.close()


# ------------------------------------------------------------------- no data

def test_empty_archive_daily_briefing(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    data = build_briefing(svc, "daily")
    assert data["messages"]["total"] == 0
    assert data["chats"] == []
    assert data["media"]["total"] == 0
    text = render_briefing_text(data)
    assert "Bu dönemde yeni mesaj yok" in text
    store.close()


def test_future_date_briefing_is_empty(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    seed(store, _cfg)
    data = build_briefing(svc, "daily", date="2030-01-01")
    assert data["messages"]["total"] == 0
    store.close()


# --------------------------------------------------------- truncation

def test_digest_truncation_flagged_with_warning(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    base = datetime(2026, 12, 29, 6, 0, tzinfo=UTC)
    msgs = []
    for i in range(510):
        msgs.append(nz.normalize_message({
            "msg_id": f"d{i}", "chat_jid": "bulk@g.us", "chat_name": "Bulk",
            "sender_jid": "905001112233@s.whatsapp.net", "sender_name": "Ali",
            "sent_at": (base + timedelta(minutes=i)).isoformat(),
            "kind": "text", "text": f"mesaj numarası {i} sabotaj kaptan",
        }))
    store.store_messages(msgs)
    data = build_briefing(svc, "daily", date=DAY)
    assert data["messages"]["total"] == 510
    assert data["messages"]["truncated"] is True
    assert data["messages"]["returned"] < 510
    assert any("özetlendi" in w for w in data["warnings"])
    store.close()


# ------------------------------------------------------------------ rendering

def test_render_daily_turkish(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    make_tasks(cfg)
    data = build_briefing(svc, "daily", date=DAY)
    text = render_briefing_text(data)
    assert "GÜNLÜK BRIEFING" in text
    assert "29 Aralık 2026 Salı" in text
    assert "Mesajlar: 6 mesaj, 2 sohbet, 2 gönderen" in text
    assert "Arkadaslar — 5 mesaj" in text
    assert "Medya: 1 (image 1)" in text
    assert "Görevler:" in text
    assert "sınav görevi" in text and "gecikmiş görev" in text
    assert "(Europe/Istanbul)" in text
    store.close()


def test_render_weekly_heading_and_range(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    seed(store, _cfg)
    data = build_briefing(svc, "weekly", date="2026-12-30")
    text = render_briefing_text(data)
    assert "HAFTALIK BRIEFING" in text
    assert "28 Aralık 2026 – 3 Ocak 2027 Pazar" in text
    assert "Mesajlar: 9 mesaj" in text
    store.close()


def test_render_tolerates_missing_keys():
    text = render_briefing_text({"kind": "briefing", "period": "daily"})
    assert "GÜNLÜK BRIEFING" in text
    assert "Bu dönemde yeni mesaj yok" in text


# ------------------------------------------------------------------ sidecar

def test_save_and_load_briefings_roundtrip(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    daily = build_briefing(svc, "daily", date=DAY)
    weekly = build_briefing(svc, "weekly", date="2026-12-30")

    saved = save_briefing(svc, daily)
    assert saved["updated"] is True
    assert saved["path"] == str(cfg.storage.root / "briefings" / "briefings.sqlite")
    assert Path(saved["path"]).is_file()
    save_briefing(svc, weekly)

    rows = load_briefings(svc)
    assert len(rows) == 2
    assert rows[0]["anchor_date"] >= rows[-1]["anchor_date"]
    payloads = {r["period"]: r["briefing"] for r in rows}
    assert payloads["daily"]["messages"]["total"] == 6
    assert payloads["weekly"]["messages"]["total"] == 9
    assert len(load_briefings(svc, period="daily")) == 1

    # re-saving the same period/anchor replaces instead of duplicating
    daily2 = build_briefing(svc, "daily", date=DAY)
    save_briefing(svc, daily2)
    assert len(load_briefings(svc)) == 2

    assert load_briefings(svc) is not None
    store.close()


def test_save_briefing_requires_anchor(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    with pytest.raises(ValueError):
        save_briefing(svc, {"period": "daily"})
    store.close()


def test_sidecar_missing_returns_empty(tmp_path):
    svc, _cfg, store = make_service(tmp_path)
    assert load_briefings(svc) == []
    store.close()


# ------------------------------------------------------- main DB stays intact

def test_briefing_never_writes_main_db(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    make_tasks(cfg)
    db_path = cfg.storage.db_path
    before = db_fingerprint(db_path)
    data = build_briefing(svc, "daily", date=DAY)
    _ = render_briefing_text(data)
    save_briefing(svc, data)
    _ = load_briefings(svc)
    assert db_fingerprint(db_path) == before
    # the sidecar lives outside the main db dir
    assert (cfg.storage.root / "briefings" / "briefings.sqlite").is_file()
    store.close()
