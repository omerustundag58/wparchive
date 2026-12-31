"""Tests for wparchive.profiles: extractive person/chat/topic profiles.

Offline: temp Store/Config, no network, no sidecars, no LLM.  The main
archive DB is never written by any profile call.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wparchive import normalize as nz
from wparchive.config import ensure_dirs, load_config
from wparchive.profiles import (
    chat_profile,
    person_profile,
    render_profile_text,
    topic_timeline,
)
from wparchive.service import ArchiveLookupError, ArchiveService, ArchiveValueError
from wparchive.store import Store

ALI_JID = "905001112233@s.whatsapp.net"
AYSE_JID = "905004445566@s.whatsapp.net"
ALI2_JID = "905009998877@s.whatsapp.net"
CHAT1_JID = "1234-5678@g.us"


def make_service(tmp_path: Path):
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text(
        f'[storage]\nroot = "{tmp_path / "root"}"\n[semantic]\nenabled = false\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    ensure_dirs(cfg)
    store = Store(cfg.storage.db_path)
    return ArchiveService(store, cfg), cfg, store


def add_msg(store, msg_id, chat_jid, chat_name, sent_at, *,
            sender_jid=ALI_JID, sender_name="Ali",
            kind="text", text=None, caption=None):
    return store.store_message(nz.normalize_message({
        "msg_id": msg_id, "chat_jid": chat_jid, "chat_name": chat_name,
        "sender_jid": sender_jid, "sender_name": sender_name,
        "sent_at": sent_at, "kind": kind, "text": text, "caption": caption,
    }))


def seed(store, cfg):
    sha = "b" * 64
    img = cfg.storage.media_dir / "cd" / f"{sha}.webp"
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"fake-image")
    store.upsert_media({"sha256": sha, "path": str(img), "mime": "image/webp",
                        "orig_size": 10, "stored_size": 10, "compressed": 0})

    # chat 1: Arkadaslar (group)
    row_m1 = add_msg(store, "m1", CHAT1_JID, "Arkadaslar",
                     "2026-12-29T09:00:00+00:00", text="sınav tarihi belli oldu")
    add_msg(store, "m2", CHAT1_JID, "Arkadaslar", "2026-12-29T10:00:00+00:00",
            sender_jid=AYSE_JID, sender_name="Ayşe", text="sınav saat kaçta")
    add_msg(store, "m3", CHAT1_JID, "Arkadaslar", "2026-12-30T09:00:00+00:00",
            text="toplantı yarın")
    row_m4 = add_msg(store, "m4", CHAT1_JID, "Arkadaslar",
                     "2026-12-30T10:00:00+00:00", kind="image", caption="diagram")
    chat1_id = store.get_chat_by_jid(CHAT1_JID)["id"]
    store.set_media_sha256(int(chat1_id), "m4", sha)
    row_m5 = add_msg(store, "m5", CHAT1_JID, "Arkadaslar",
                     "2026-12-31T09:00:00+00:00", text="oops")
    store.apply_deletion(nz.normalize_deletion({"msg_id": "m5", "chat_jid": CHAT1_JID}))
    # chat 2: DM named Ali
    add_msg(store, "m6", ALI_JID, "Ali", "2026-12-29T12:00:00+00:00",
            text="sınav hakkında konuşalım")
    return int(row_m1)


# ------------------------------------------------------------------- person

def test_person_profile_counts_and_timeline(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = person_profile(svc, "ali")

    assert data["kind"] == "person"
    assert data["sender"]["jid"] == ALI_JID
    assert data["sender"]["name"] == "Ali"
    assert data["sender"]["verified"] is True
    assert data["sender"]["matched_by"] == "exact_name"

    stats = data["stats"]
    assert stats["messages"] == 5          # m1, m3, m4, m5(deleted), m6
    assert stats["media"] == 1
    assert stats["deleted"] == 1
    assert stats["chats"] == 2
    assert stats["first_activity"] == "2026-12-29T12:00:00+03:00"
    assert stats["last_activity"] == "2026-12-31T12:00:00+03:00"

    timeline = data["timeline"]
    assert [e["msg_id"] for e in timeline] == ["m1", "m6", "m3", "m4", "m5"]
    assert timeline[0]["sent_at_local"] == "2026-12-29T12:00:00+03:00"
    assert all(timeline[i]["sent_at_local"] <= timeline[i + 1]["sent_at_local"]
               for i in range(len(timeline) - 1))
    assert timeline[3]["media"] is True
    assert timeline[4]["is_deleted"] is True

    by_chat = {c["chat"]: c["count"] for c in data["chats"]}
    assert by_chat == {"Arkadaslar": 4, "Ali": 1}
    store.close()


def test_person_profile_limit_keeps_most_recent_chronological(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = person_profile(svc, "ali", limit=2)
    assert [e["msg_id"] for e in data["timeline"]] == ["m4", "m5"]
    assert data["stats"]["timeline_events"] == 2
    # exact activity bounds are independent of the timeline window
    assert data["stats"]["first_activity"] == "2026-12-29T12:00:00+03:00"
    store.close()


def test_person_turkish_fold_and_prefix_matching(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    assert person_profile(svc, "ALİ")["sender"]["jid"] == ALI_JID
    ayse = person_profile(svc, "ayşe")
    assert ayse["sender"]["jid"] == AYSE_JID
    assert ayse["sender"]["matched_by"] == "exact_name"
    # unique prefix match, flagged as not exactly verified
    pref = person_profile(svc, "ay")
    assert pref["sender"]["jid"] == AYSE_JID
    assert pref["sender"]["matched_by"] == "name_prefix"
    assert pref["sender"]["verified"] is False
    store.close()


def test_person_by_jid(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = person_profile(svc, ALI_JID)
    assert data["sender"]["matched_by"] == "jid"
    assert data["sender"]["verified"] is True
    assert data["stats"]["messages"] == 5
    store.close()


def test_person_not_found_raises_actionable(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    with pytest.raises(ArchiveLookupError) as exc:
        person_profile(svc, "zeynep")
    assert exc.value.code == "sender_not_found"
    assert "list_senders" in str(exc.value)
    with pytest.raises(ArchiveValueError):
        person_profile(svc, "   ")
    store.close()


def test_person_ambiguous_raises_with_candidates(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    add_msg(store, "m7", "999@g.us", "DigerGrup", "2026-12-29T08:00:00+00:00",
            sender_jid=ALI2_JID, sender_name="Ali", text="selam")
    with pytest.raises(ArchiveLookupError) as exc:
        person_profile(svc, "Ali")
    assert exc.value.code == "ambiguous_sender"
    msg = str(exc.value)
    assert ALI_JID in msg and ALI2_JID in msg
    store.close()


# --------------------------------------------------------------------- chat

def test_chat_profile_counts_participants_timeline(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = chat_profile(svc, "arkadaslar")

    assert data["kind"] == "chat"
    assert data["chat"]["name"] == "Arkadaslar"
    assert data["chat"]["jid"] == CHAT1_JID
    assert data["chat"]["kind"] == "group"

    stats = data["stats"]
    assert stats["messages"] == 5
    assert stats["media"] == 1
    assert stats["deleted"] == 1
    assert stats["window_messages"] == 5
    assert stats["first_activity"] == "2026-12-29T12:00:00+03:00"
    assert stats["last_activity"] == "2026-12-31T12:00:00+03:00"

    participants = data["participants"]
    assert participants[0] == {"sender": "Ali", "count": 4, "media": 1}
    assert {"sender": "Ayşe", "count": 1, "media": 0} in participants

    timeline = data["timeline"]
    assert [e["msg_id"] for e in timeline] == ["m1", "m2", "m3", "m4", "m5"]
    assert all(timeline[i]["sent_at_local"] <= timeline[i + 1]["sent_at_local"]
               for i in range(len(timeline) - 1))
    assert timeline[0]["chat"] == "Arkadaslar"
    store.close()


def test_chat_profile_missing_and_ambiguous(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    with pytest.raises(ArchiveLookupError) as exc:
        chat_profile(svc, "olmayan sohbet xyz")
    assert exc.value.code == "chat_not_found"
    with pytest.raises(ArchiveValueError):
        chat_profile(svc, "")
    # two chats sharing the same prefix -> ambiguous, error lists both
    store.ensure_chat("111@g.us", "Test 1", "group")
    store.ensure_chat("222@g.us", "Test 2", "group")
    with pytest.raises(ArchiveLookupError) as exc:
        chat_profile(svc, "test")
    assert exc.value.code == "ambiguous_chat"
    assert "111@g.us" in str(exc.value) and "222@g.us" in str(exc.value)
    store.close()


def test_chat_profile_by_id_alternatives(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    chat_id = seed(store, cfg)
    data = chat_profile(svc, str(chat_id))
    assert data["chat"]["id"] == chat_id
    assert data["stats"]["messages"] == 5
    store.close()


# -------------------------------------------------------------------- topic

def test_topic_timeline_chronological_with_snippets(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = topic_timeline(svc, "sınav")

    assert data["kind"] == "topic"
    assert data["query"] == "sınav"
    assert data["stats"]["total"] == 3       # m1, m2, m6
    assert data["stats"]["pool_covered"] is True
    assert data["stats"]["truncated"] is False

    timeline = data["timeline"]
    assert [e["msg_id"] for e in timeline] == ["m1", "m2", "m6"]
    assert [e["sent_at_local"] for e in timeline] == [
        "2026-12-29T12:00:00+03:00",
        "2026-12-29T13:00:00+03:00",
        "2026-12-29T15:00:00+03:00",
    ]
    assert all("sınav" in (e.get("snippet") or "").lower() for e in timeline)
    assert {e["chat"] for e in timeline} == {"Arkadaslar", "Ali"}
    store.close()


def test_topic_multi_keyword_is_and(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = topic_timeline(svc, ["sınav", "saat"])
    assert data["stats"]["total"] == 1
    assert [e["msg_id"] for e in data["timeline"]] == ["m2"]
    store.close()


def test_topic_limit_keeps_most_recent(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    data = topic_timeline(svc, "sınav", limit=2)
    assert data["stats"]["total"] == 3
    assert data["stats"]["truncated"] is True
    assert [e["msg_id"] for e in data["timeline"]] == ["m2", "m6"]
    store.close()


def test_topic_chat_filter_and_empty_results(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    chat_id = seed(store, cfg)
    dm = chat_profile(svc, "Ali")["chat"]["id"]
    data = topic_timeline(svc, "sınav", chat=dm)
    assert data["stats"]["total"] == 1
    assert data["timeline"][0]["chat_id"] == dm

    none = topic_timeline(svc, "fincan takvimi")
    assert none["stats"]["total"] == 0
    assert none["timeline"] == []

    with pytest.raises(ArchiveValueError):
        topic_timeline(svc, "   ")
    with pytest.raises(ArchiveValueError):
        topic_timeline(svc, [])
    store.close()


# ---------------------------------------------------------------- rendering

def test_render_person_profile_text(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    text = render_profile_text(person_profile(svc, "ali"))
    assert "KİŞİ PROFİLİ: Ali" in text
    assert f"jid: {ALI_JID}" in text
    assert "Toplam 5 mesaj, 2 sohbette, 1 medya, 1 silinmiş" in text
    assert "İlk mesaj: 29.12.2026 12:00" in text
    assert "Son mesaj: 31.12.2026 12:00" in text
    assert "Sohbetler:" in text and "Arkadaslar — 4 mesaj" in text
    assert "Son mesajlar:" in text
    assert "[silindi]" in text and "[medya]" in text
    store.close()


def test_render_unverified_person_note(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    text = render_profile_text(person_profile(svc, "al"))
    assert "doğrulanmadı" in text
    store.close()


def test_render_chat_profile_text(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    text = render_profile_text(chat_profile(svc, "arkadaslar"))
    assert "SOHBET PROFİLİ: Arkadaslar (grup)" in text
    assert "Toplam 5 mesaj, 1 medya, 1 silinmiş" in text
    assert "Katılımcılar:" in text
    assert "Ali — 4 mesaj (1 medya)" in text
    store.close()


def test_render_topic_text(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    text = render_profile_text(topic_timeline(svc, "sınav"))
    assert 'KONU ZAMAN ÇİZELGESİ: "sınav"' in text
    assert "Toplam 3 eşleşme" in text
    assert "Tümü kronolojik sırada." in text
    assert "Zaman çizelgesi:" in text
    truncated = render_profile_text(topic_timeline(svc, "sınav", limit=1))
    assert "Son 1 tanesi gösteriliyor." in truncated

    empty = render_profile_text(topic_timeline(svc, "fincan"))
    assert "Eşleşen mesaj yok." in empty
    store.close()


def test_render_tolerates_empty_dict():
    text = render_profile_text({})
    assert "PROFİL" in text


# ---------------------------------------------------------------- paging

def test_large_history_multi_page_paths(tmp_path):
    """>200 matching messages: activity bounds, chat window and topic pool."""
    svc, cfg, store = make_service(tmp_path)
    store.ensure_chat("bulk@g.us", "Bulk", "group")
    base = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
    msgs = []
    for i in range(250):
        msgs.append(nz.normalize_message({
            "msg_id": f"b{i}", "chat_jid": "bulk@g.us", "chat_name": "Bulk",
            "sender_jid": ALI_JID, "sender_name": "Ali",
            "sent_at": (base + timedelta(minutes=i)).isoformat(),
            "kind": "text", "text": f"mesaj {i} sınav",
        }))
    store.store_messages(msgs)

    person = person_profile(svc, "ali")
    assert person["stats"]["messages"] == 250
    # oldest row lives on the last (partial) search page
    assert person["stats"]["first_activity"] == "2026-01-01T12:00:00+03:00"
    assert person["stats"]["last_activity"] == "2026-01-01T16:09:00+03:00"
    timeline = person["timeline"]
    assert len(timeline) == 50  # default limit, most recent window
    assert timeline[0]["msg_id"] == "b200"
    assert timeline[-1]["msg_id"] == "b249"

    chat = chat_profile(svc, "bulk", window=500)
    assert chat["stats"]["window_messages"] == 250  # fetched in two pages
    assert chat["participants"][0] == {"sender": "Ali", "count": 250, "media": 0}

    topic = topic_timeline(svc, "sınav")
    assert topic["stats"]["total"] == 250
    assert topic["stats"]["pool_covered"] is True
    assert topic["stats"]["events"] == 50
    assert topic["timeline"][0]["sent_at_local"] <= topic["timeline"][-1]["sent_at_local"]
    store.close()


# ------------------------------------------------------- main DB stays intact

def test_profiles_never_write_main_db(tmp_path):
    svc, cfg, store = make_service(tmp_path)
    seed(store, cfg)
    db_path = cfg.storage.db_path

    def fingerprint():
        return hashlib.sha256(db_path.read_bytes()).hexdigest()

    before = fingerprint()
    person_profile(svc, "ali")
    chat_profile(svc, "arkadaslar")
    topic_timeline(svc, "sınav")
    _ = render_profile_text(person_profile(svc, "ayşe"))
    after = fingerprint()
    assert before == after
    store.close()
