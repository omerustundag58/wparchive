"""Tests for wparchive.tasks: extraction + sidecar task store.

Self-contained: the fake main archive DB is created with raw sqlite3 using
the same chats/messages columns the extractor reads.  No network, no cloud.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wparchive.tasks import (
    TaskConfig,
    add_task,
    due_tasks,
    extract_tasks,
    get_task,
    list_tasks,
    render_tasks_text,
    set_task_status,
    task_stats,
    upcoming_tasks,
)

MAIN_SCHEMA = """
CREATE TABLE chats(
    id INTEGER PRIMARY KEY,
    jid TEXT UNIQUE NOT NULL,
    name TEXT,
    kind TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE messages(
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    msg_id TEXT NOT NULL,
    sender_jid TEXT,
    sender_name TEXT,
    sent_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT,
    caption TEXT,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, msg_id)
);
"""

NOW = datetime(2026, 12, 28, 23, 59, tzinfo=UTC)  # Mon 2026-12-28, 02:59 local (TR)
NOW_ISO = "2026-12-28T15:00:00+00:00"
TOMORROW = "2026-12-29"


def make_main_db(tmp_path: Path) -> Path:
    p = tmp_path / "archive.sqlite"
    conn = sqlite3.connect(p)
    conn.executescript(MAIN_SCHEMA)
    conn.execute(
        "INSERT INTO chats(id, jid, name, kind, created_at) VALUES(1, ?, 'Ali', 'dm', ?)",
        ("90500@s.whatsapp.net", "2026-12-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO chats(id, jid, name, kind, created_at) VALUES(2, ?, 'Arkadaslar', 'group', ?)",
        ("1234-5678@g.us", "2026-12-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    return p


def add_message(
    main: Path,
    chat_id: int,
    msg_id: str,
    text: str,
    sent_at: str,
    *,
    kind: str = "text",
    deleted: bool = False,
) -> int:
    conn = sqlite3.connect(main)
    cur = conn.execute(
        "INSERT INTO messages(chat_id, msg_id, sender_jid, sender_name, sent_at,"
        " received_at, kind, text, is_deleted) VALUES(?,?,?,?,?,?,?,?,?)",
        (chat_id, msg_id, "90500@s.whatsapp.net", "Ali", sent_at, sent_at, kind, text,
         1 if deleted else 0),
    )
    conn.commit()
    row_id = cur.lastrowid
    conn.close()
    return int(row_id)


def db_fingerprint(p: Path) -> tuple[int, int, str]:
    st = p.stat()
    return (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())


def extract(main: Path, tasks: Path, **kw) -> dict:
    return extract_tasks(main_db_path=main, tasks_db_path=tasks, now=NOW, **kw)


# ---------------------------------------------------------------- extraction


def test_reminder_with_time_high_confidence(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın saat 14:00'te sınav var bunu hatırlat",
                "2026-12-28T20:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    res = extract(main, tasks)
    assert res["inserted"] == 1
    t = list_tasks(tasks)[0]
    assert t["due_date"] == TOMORROW
    assert t["due_at"] == f"{TOMORROW}T11:00:00+00:00"  # 14:00 TR = 11:00 UTC
    assert t["all_day"] == 0
    assert t["confidence"] >= 0.8
    assert "sınav" in t["title"].lower()
    assert t["source_chat_name"] == "Ali"
    assert t["source_sent_at"] == "2026-12-28T20:00:00+00:00"
    assert t["status"] == "pending"


def test_all_day_tomorrow(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", "2026-12-28T10:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    t = list_tasks(tasks)[0]
    assert t["due_date"] == TOMORROW
    assert t["due_at"] is None
    assert t["all_day"] == 1
    assert 0.35 <= t["confidence"] < 0.8  # medium


def test_weekday_resolution_and_local_day_boundary(tmp_path):
    main = make_main_db(tmp_path)
    # Monday 2026-12-28 noon local -> "Cuma" = next Friday = 2027-01-01.
    add_message(main, 2, "201", "Cuma günü ödev teslimi var", "2026-12-28T09:00:00+00:00")
    # Message sent 21:30 UTC = 00:30 next day local (TR): "bugün" is the next local day.
    add_message(main, 2, "202", "bugün toplantı var", "2026-12-28T21:30:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    by_msg = {t["source_msg_id"]: t for t in list_tasks(tasks)}
    assert by_msg["201"]["due_date"] == "2027-01-01"
    assert by_msg["201"]["all_day"] == 1
    assert by_msg["202"]["due_date"] == TOMORROW  # local day rolled over


def test_turkish_time_suffix_forms(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "saat 9'da doktorda randevum var",
                "2026-12-28T05:00:00+00:00")
    add_message(main, 1, "102", "14:30'da toplantı var", "2026-12-28T08:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    res = extract(main, tasks)
    assert res["inserted"] == 2
    by_msg = {t["source_msg_id"]: t for t in list_tasks(tasks)}
    # 09:00 local = 06:00 UTC, same local day
    assert by_msg["101"]["due_at"] == "2026-12-28T06:00:00+00:00"
    assert by_msg["101"]["due_date"] == "2026-12-28"
    assert by_msg["101"]["all_day"] == 0
    assert by_msg["102"]["due_at"] == "2026-12-28T11:30:00+00:00"


def test_english_reminders(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101",
                "Don't forget dentist appointment tomorrow at 3 pm",
                "2026-12-28T18:00:00+00:00")
    add_message(main, 2, "201", "Meeting with the doctor next week", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    by_msg = {t["source_msg_id"]: t for t in list_tasks(tasks)}
    assert by_msg["101"]["due_date"] == TOMORROW
    assert by_msg["101"]["due_at"] == f"{TOMORROW}T12:00:00+00:00"  # 15:00 TR
    assert by_msg["101"]["all_day"] == 0
    assert by_msg["101"]["confidence"] >= 0.8
    # next week -> +7 days, date only
    assert by_msg["201"]["due_date"] == "2027-01-04"
    assert by_msg["201"]["due_at"] is None


def test_non_actionable_messages_produce_nothing(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "bugün hava çok güzel", "2026-12-28T10:00:00+00:00")
    add_message(main, 1, "102", "Selam! Nasılsın?", "2026-12-28T10:05:00+00:00")
    add_message(main, 1, "103", "sınav zormuş", "2026-12-28T10:10:00+00:00")
    add_message(main, 1, "104", "👍", "2026-12-28T10:15:00+00:00", kind="reaction")
    add_message(main, 2, "201", "anket: kim geliyor", "2026-12-28T10:20:00+00:00", kind="poll")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    res = extract(main, tasks)
    assert res["scanned"] == 3  # reaction + poll excluded from the query
    assert res["candidates"] == []
    assert res["inserted"] == 0
    assert list_tasks(tasks) == []


def test_explicit_reminder_without_date(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Bunu sakın unutma", "2026-12-28T12:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    t = list_tasks(tasks)[0]
    assert t["due_date"] is None
    assert t["due_at"] is None
    assert t["all_day"] == 1
    assert 0.35 <= t["confidence"] < 0.7  # lower than a dated reminder


def test_deleted_messages_skipped(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın fatura ödemesi hatırlat", NOW_ISO, deleted=True)
    add_message(main, 1, "102", "Yarın fatura ödemesi hatırlat", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    assert res_count(tasks) == 1
    # opt-in: deleted messages are extracted too
    tasks2 = tmp_path / "tasks2" / "tasks.sqlite"
    extract(main, tasks2, config=TaskConfig(include_deleted=True))
    assert res_count(tasks2) == 2


def res_count(tasks: Path) -> int:
    return len(list_tasks(tasks))


def test_cursor_incremental_and_force_idempotent(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    add_message(main, 1, "102", "bugün toplantı var", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"

    r1 = extract(main, tasks)
    assert (r1["scanned"], r1["inserted"], r1["cursor_to"]) == (2, 2, 2)

    # New message later: only the delta is scanned.
    add_message(main, 2, "201", "Cuma günü ödev teslimi var", NOW_ISO)
    r2 = extract(main, tasks)
    assert (r2["scanned"], r2["inserted"], r2["cursor_from"]) == (1, 1, 2)

    # force rescans everything but never duplicates.
    r3 = extract(main, tasks, force=True)
    assert r3["scanned"] == 3
    assert r3["inserted"] == 0
    assert r3["duplicates_skipped"] == 3
    assert res_count(tasks) == 3

    # plain rerun: nothing new
    r4 = extract(main, tasks)
    assert r4["scanned"] == 0 and r4["inserted"] == 0


def test_dry_run_writes_nothing(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    tasks = tmp_path / "deep" / "tasks.sqlite"
    res = extract(main, tasks, dry_run=True)
    assert len(res["candidates"]) == 1
    assert res["candidates"][0]["title"] == "Yarın sınav var"
    assert not tasks.exists()
    assert not tasks.parent.exists() or not any(tasks.parent.iterdir())


def test_min_confidence_filter(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın saat 14:00'te sınav var bunu hatırlat", NOW_ISO)
    add_message(main, 1, "102", "Yarın sınav var", NOW_ISO)  # medium only
    add_message(main, 1, "103", "Bunu sakın unutma", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks, config=TaskConfig(min_confidence=0.5))
    titles = [t["title"] for t in list_tasks(tasks)]
    assert len(titles) == 2
    assert any("sınav var bunu hatırlat" in t for t in titles)
    assert any("unutma" in t for t in titles)


def test_limit_scans_prefix_and_advances_cursor(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    add_message(main, 1, "102", "Yarın ödev teslimi var", NOW_ISO)
    add_message(main, 1, "103", "bugün toplantı var", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    r1 = extract(main, tasks, limit=2)
    assert (r1["scanned"], r1["inserted"], r1["cursor_to"]) == (2, 2, 2)
    r2 = extract(main, tasks, limit=2)
    assert (r2["scanned"], r2["cursor_from"]) == (1, 2)
    assert res_count(tasks) == 3


def test_since_id_override(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    add_message(main, 1, "102", "Yarın ödev teslimi var", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    r = extract(main, tasks, since_id=1)
    assert r["scanned"] == 1 and r["cursor_from"] == 1


def test_main_db_untouched(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    add_message(main, 1, "102", "bugün toplantı var", NOW_ISO)
    before = db_fingerprint(main)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    extract(main, tasks, force=True)
    assert db_fingerprint(main) == before
    assert not Path(str(main) + "-wal").exists()
    assert not Path(str(main) + "-journal").exists()


def test_lookback_window(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", "2026-12-28T10:00:00+00:00")
    add_message(main, 1, "102", "Yarın ödev teslimi var", "2026-12-01T10:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks, config=TaskConfig(lookback_days=7))
    assert res_count(tasks) == 1


# ------------------------------------------------------- read-only sidecar APIs


def test_absolute_dates_and_dot_clock_disambiguation(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "takvime ekle: doktor randevüsü 15.01.2027 10:30", NOW_ISO)
    add_message(main, 1, "102", "hatırlat fatura son 30.12", NOW_ISO)
    add_message(main, 1, "103", "toplantı 9.30'da başlıyor", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    by_msg = {t["source_msg_id"]: t for t in list_tasks(tasks)}
    assert by_msg["101"]["due_date"] == "2027-01-15"
    assert by_msg["101"]["due_at"] == "2027-01-15T07:30:00+00:00"  # 10:30 TR
    assert by_msg["102"]["due_date"] == "2026-12-30"
    # "9.30" is a time, not September 30th
    assert by_msg["103"]["due_at"] == "2026-12-28T06:30:00+00:00"
    assert by_msg["103"]["due_date"] == "2026-12-28"


def test_past_regret_and_bare_cue_noise(tmp_path):
    """Live-extraction noise: past regret / already-done / bare cue words."""
    main = make_main_db(tmp_path)
    noise = [
        "Pardon unuttum",
        "Bu kimdi unuttum",
        "İsmini unuttum",
        "Saçımı kestirmeyi unuttum",
        "Hmm iyi hatırlattın",
        "hatırlatmak istedim",
        "hepinizi tek tek not aldım",
        "Kanka not alicam",
        "Benimde not tutmam lazım",
        "Ajanda aldım",
        "Unutma",
        "thanks for the reminder",
    ]
    for i, text in enumerate(noise):
        add_message(main, 1, str(100 + i), text, NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    res = extract(main, tasks)
    assert res["inserted"] == 0
    assert list_tasks(tasks, status=None) == []


def test_bare_cue_with_object_and_future_not_al(tmp_path):
    main = make_main_db(tmp_path)
    # explicit object keeps a bare strong cue actionable
    add_message(main, 1, "101", "Şunu hatırlat", NOW_ISO)
    # future intent + real content survives
    add_message(main, 2, "201", "not al: proje teslimi haftaya", NOW_ISO)
    # past "not aldım" is not a cue even with a date word
    add_message(main, 2, "202", "yarınki toplantıyı not aldım", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    by_msg = {t["source_msg_id"]: t for t in list_tasks(tasks, status=None)}
    assert set(by_msg) == {"101", "201"}
    assert by_msg["101"]["due_date"] is None
    assert by_msg["101"]["confidence"] == pytest.approx(0.55)
    assert by_msg["201"]["due_date"] == "2027-01-04"  # haftaya = +7 days
    assert by_msg["201"]["confidence"] >= 0.6


def test_dot_clock_with_suffix_not_absolute_date(tmp_path):
    """Live bug: 'saat 17.10da' must be 17:10 tomorrow, not 17 October."""
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın saat 17.10da veli toplantısı vardır",
                "2026-12-28T12:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    t = list_tasks(tasks)[0]
    assert t["due_date"] == TOMORROW
    assert t["due_at"] == f"{TOMORROW}T14:10:00+00:00"  # 17:10 TR
    assert t["all_day"] == 0


def test_month_name_date_and_saat_hh_mm(tmp_path):
    """Live bug: '24 Aralık ... saat 21 00' must be Dec 24 21:00 local."""
    main = make_main_db(tmp_path)
    add_message(main, 1, "101",
                "Performans ödevleri 24 Aralık akşam saat 21 00 son.",
                "2026-12-18T12:00:00+00:00")
    add_message(main, 1, "102", "Sınav 3 Ocak'ta", NOW_ISO)  # day + month, all-day
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    by_msg = {t["source_msg_id"]: t for t in list_tasks(tasks)}
    assert by_msg["101"]["due_date"] == "2026-12-24"
    assert by_msg["101"]["due_at"] == "2026-12-24T18:00:00+00:00"  # 21:00 TR
    assert by_msg["101"]["all_day"] == 0
    assert by_msg["102"]["due_date"] == "2027-01-03"
    assert by_msg["102"]["due_at"] is None


def test_readonly_apis_never_create(tmp_path):
    tasks = tmp_path / "missing" / "tasks.sqlite"
    for fn in (
        lambda: list_tasks(tasks),
        lambda: upcoming_tasks(tasks),
        lambda: get_task(tasks, 1),
        lambda: task_stats(tasks),
        lambda: due_tasks(tasks),
    ):
        with pytest.raises(FileNotFoundError):
            fn()
    assert not tasks.exists()
    assert not tasks.parent.exists()


def test_list_get_search_filter(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    add_message(main, 2, "201", "Yarın ödev teslimi var", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)

    all_tasks = list_tasks(tasks, status=None)
    assert len(all_tasks) == 2
    assert [t["source_chat_id"] for t in list_tasks(tasks, source_chat_id=2)] == [2]
    hits = list_tasks(tasks, status=None, search="SINAV")  # Turkish-insensitive fold
    assert len(hits) == 1 and "sınav" in hits[0]["title"].lower()
    assert get_task(tasks, all_tasks[0]["id"])["title"] == all_tasks[0]["title"]
    assert get_task(tasks, 9999) is None


def test_status_flow_and_stats(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)
    tid = list_tasks(tasks)[0]["id"]

    assert set_task_status(tasks, tid, "done")["status"] == "done"
    assert list_tasks(tasks) == []  # pending only by default
    assert list_tasks(tasks, status="done")[0]["id"] == tid
    set_task_status(tasks, tid, "pending")
    set_task_status(tasks, tid, "dismissed")
    stats = task_stats(tasks)
    assert stats["dismissed"] == 1 and stats["pending"] == 0 and stats["total"] == 1

    with pytest.raises(ValueError):
        set_task_status(tasks, tid, "archived")
    with pytest.raises(ValueError):
        list_tasks(tasks, status="bogus")
    assert set_task_status(tasks, 4242, "done") is None


def test_upcoming_window_and_overdue_sorting(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın saat 14:00'te sınav var bunu hatırlat",
                "2026-12-28T20:00:00+00:00")
    add_message(main, 1, "102", "Yarın sınav var", NOW_ISO)
    add_message(main, 1, "103", "Cuma günü ödev teslimi var", "2026-12-28T09:00:00+00:00")
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)

    now = datetime(2026, 12, 29, 6, 0, tzinfo=UTC)  # 09:00 TR, Tue
    up = upcoming_tasks(tasks, now=now, days=7)
    assert len(up) == 3
    # strictly by effective due moment: all-day tomorrow (midnight anchor),
    # then the timed task (14:00 TR tomorrow), then all-day Friday
    assert [t["source_msg_id"] for t in up] == ["102", "101", "103"]
    assert up[1]["due_at"] == f"{TOMORROW}T11:00:00+00:00"
    assert all(t["overdue"] is False for t in up)

    # far-future task excluded; manual overdue task first, flagged
    overdue = add_task(tasks, "Eski fatura", due_date="2026-12-27")
    far = add_task(tasks, "Uzak plan", due_date="2027-06-01")
    up2 = upcoming_tasks(tasks, now=now, days=7)
    assert up2[0]["id"] == overdue["id"] and up2[0]["overdue"] is True
    assert far["id"] not in {t["id"] for t in up2}
    assert all(t["due_in_days"] is not None and t["due_in_days"] <= 7 for t in up2)

    # overdue excluded on demand; undated task only when asked
    undated = add_task(tasks, "Tarihsiz hatırlatma")
    up3 = upcoming_tasks(tasks, now=now, days=7, include_overdue=False)
    assert overdue["id"] not in {t["id"] for t in up3}
    assert undated["id"] not in {t["id"] for t in upcoming_tasks(tasks, now=now)}
    assert undated["id"] in {
        t["id"] for t in upcoming_tasks(tasks, now=now, include_undated=True)
    }


def test_manual_add_and_timezone_conversion(tmp_path):
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    t = add_task(tasks, "İlaç al", due_at="2026-12-29 14:00")  # naive -> local TR
    assert t["all_day"] == 0
    assert t["due_at"] == f"{TOMORROW}T11:00:00+00:00"
    assert t["due_date"] == TOMORROW
    assert t["source_chat_id"] is None and t["source_msg_id"] is None

    t2 = add_task(tasks, "Doğum günü", due_date="2027-01-15")
    assert t2["all_day"] == 1 and t2["due_at"] is None

    with pytest.raises(ValueError):
        add_task(tasks, "   ")
    with pytest.raises(ValueError):
        add_task(tasks, "Bozuk", due_date="29.12.2026")

    before = db_fingerprint(tasks)
    assert upcoming_tasks(tasks) != []  # reads fine, still read-only
    assert db_fingerprint(tasks) == before


def test_due_tasks_window(tmp_path):
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    now = datetime(2026, 12, 29, 6, 0, tzinfo=UTC)  # 09:00 TR
    soon = add_task(tasks, "Yakın randevu", due_at="2026-12-29T06:30:00+00:00")
    today_all_day = add_task(tasks, "Bugünkü iş", due_date="2026-12-29")
    stale = add_task(tasks, "Çok eski", due_date="2026-12-19")
    old = add_task(tasks, "Dünkü iş", due_date="2026-12-28")

    due = due_tasks(tasks, now=now, window_minutes=120)
    ids = {t["id"] for t in due}
    by_id = {t["id"]: t for t in due}
    assert soon["id"] in ids and by_id[soon["id"]]["overdue"] is False
    assert today_all_day["id"] in ids and by_id[today_all_day["id"]]["overdue"] is False
    assert old["id"] in ids and by_id[old["id"]]["overdue"] is True
    assert stale["id"] not in ids  # older than max_overdue_days=7
    assert due[0]["id"] == old["id"]  # sorted by due moment
    assert due[-1]["id"] == soon["id"]

    # done tasks never fire
    set_task_status(tasks, soon["id"], "done")
    ids2 = {t["id"] for t in due_tasks(tasks, now=now, window_minutes=120)}
    assert soon["id"] not in ids2


def test_render_tasks_text(tmp_path):
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    t1 = add_task(tasks, "Sınav çalış", due_date="2026-12-29")
    add_task(tasks, "Fatura öde", due_date="2026-12-27")
    # upcoming_tasks annotates `overdue`; render it for CLI/notification output
    now = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)
    text = render_tasks_text(upcoming_tasks(tasks, now=now))
    assert t1["title"] in text
    assert "[ ]" in text and "!gecikti" in text and "#" in text
    assert render_tasks_text([]) == ""


def test_sidecar_dir_and_file_permissions(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    tasks = tmp_path / "secure" / "tasks.sqlite"
    extract(main, tasks)
    import os
    assert (os.stat(tasks.parent).st_mode & 0o777) == 0o700
    assert (os.stat(tasks).st_mode & 0o777) == 0o600


def test_extraction_does_not_touch_sidecar_on_dry_run_twice(tmp_path):
    main = make_main_db(tmp_path)
    add_message(main, 1, "101", "Yarın sınav var", NOW_ISO)
    tasks = tmp_path / "tasks" / "tasks.sqlite"
    extract(main, tasks)  # real run
    before = db_fingerprint(tasks)
    res = extract(main, tasks, dry_run=True)
    assert res["scanned"] == 0  # cursor already at end
    assert db_fingerprint(tasks) == before
