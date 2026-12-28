"""store.py tests: schema, FTS, dedup, revoke rules, transactions, backup."""

import sqlite3

import pytest

from wparchive import normalize as nz


def msg(msg_id="m1", chat="120363@g.us", text="merhaba dünya", **kw):
    base = {
        "msg_id": msg_id,
        "chat_jid": chat,
        "chat_name": kw.pop("chat_name", "Test Grubu"),
        "sender_jid": "15551234567@s.whatsapp.net",
        "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00",
        "kind": kw.pop("kind", "text"),
        "text": text,
    }
    base.update(kw)
    return nz.normalize_message(base)


def test_schema_and_fts(store):
    store.store_message(msg())
    rows = store.search(q="merhaba")
    assert len(rows) == 1
    assert rows[0]["text"] == "merhaba dünya"
    assert rows[0]["chat_kind"] == "group"


def test_duplicate_merge(store):
    store.store_message(msg())
    # history sync repeats the same message with no text (must not blank it)
    store.store_message(msg(text=None, kind="other"))
    rows = store.search(q="merhaba")
    assert store.count_messages() == 1
    assert rows[0]["text"] == "merhaba dünya"


def test_revoke_found_keeps_original(store):
    store.store_message(msg(text="gizli metin", caption="albüBaşlık", kind="image"))
    store.upsert_media(
        {"sha256": "a" * 64, "path": "/tmp/a.webp", "mime": "image/webp",
         "orig_size": 10, "stored_size": 8, "compressed": 1}
    )
    store.set_media_sha256(1, "m1", "a" * 64)

    d = nz.normalize_deletion({"msg_id": "m1", "chat_jid": "120363@g.us", "deleted_by": "1555@s.whatsapp.net"})
    assert store.apply_deletion(d) == "deleted"

    row = store.get_message_row(1, "m1")
    assert row["is_deleted"] == 1
    assert row["text"] == "gizli metin"          # original kept
    assert row["caption"] == "albüBaşlık"
    assert row["media_sha256"] == "a" * 64
    assert row["deleted_by"] == "1555@s.whatsapp.net"
    assert row["deleted_at"]
    # deleted message still searchable, with its original text
    hits = store.search(q="gizli", deleted=True)
    assert len(hits) == 1


def test_revoke_missing_then_recovered(store):
    d = nz.normalize_deletion({"msg_id": "gone", "chat_jid": "120363@g.us"})
    assert store.apply_deletion(d) == "tombstone"
    row = store.get_message_row(1, "gone")
    assert row["deletion_note"] == "original_missing"
    assert row["is_deleted"] == 1

    # later the original arrives via history sync
    store.store_message(msg(msg_id="gone", text="asıl metin", kind="text"))
    row = store.get_message_row(1, "gone")
    assert row["text"] == "asıl metin"           # filled in
    assert row["is_deleted"] == 1                # still marked deleted
    assert row["deletion_note"] == "original_recovered_later"


def test_revoke_repeat_is_idempotent(store):
    store.store_message(msg(msg_id="m2"))
    d = nz.normalize_deletion({"msg_id": "m2", "chat_jid": "120363@g.us"})
    assert store.apply_deletion(d) == "deleted"
    assert store.apply_deletion(d) == "tombstone"  # already deleted -> tombstone path
    row = store.get_message_row(1, "m2")
    assert row["text"] == "merhaba dünya"
    assert store.count_messages() == 1


def test_transaction_rollback(store):
    with pytest.raises(RuntimeError):
        with store._tx():
            store.store_message(msg(msg_id="tx1"))
            raise RuntimeError("boom")
    assert store.count_messages() == 0
    # chat row also rolled back
    with store._lock:
        chats = store._conn.execute("SELECT COUNT(*) c FROM chats").fetchone()["c"]
    assert chats == 0


def test_nested_transaction_joins_outer(store):
    with store._tx():
        store.store_message(msg(msg_id="tx2"))
    assert store.count_messages() == 1


def test_media_upsert_and_get(store):
    store.upsert_media(
        {"sha256": "b" * 64, "path": "/x/b.webp", "mime": "image/webp",
         "orig_size": 100, "stored_size": 90, "width": 100, "height": 50,
         "duration": None, "compressed": 1}
    )
    got = store.get_media("b" * 64)
    assert got["stored_size"] == 90
    assert store.get_media("z" * 64) is None
    # invalid sha (path traversal attempt) -> None
    assert store.get_media("../evil") is None


def test_search_filters(store):
    store.store_message(msg(msg_id="a", chat="120363@g.us", text="kedivar"))
    store.store_message(
        msg(msg_id="b", chat="15550001111@s.whatsapp.net", text="kopekvar",
            chat_name="Bob", kind="text")
    )
    assert len(store.search(q="kedivar")) == 1
    assert len(store.search(chat="15550001111@s.whatsapp.net")) == 1
    assert len(store.search(sender="Ali")) == 2
    assert len(store.search(date_from="2026-12-14T00:00:00+00:00")) == 2
    assert len(store.search(date_to="2026-12-13T00:00:00+00:00")) == 0
    # bad fts syntax falls back to LIKE without exploding
    assert len(store.search(q='"unclosed')) == 0


def test_backup(store, cfg):
    store.store_message(msg())
    dest = cfg.storage.backup_dir / "wparchive-test.sqlite"
    store.backup_to(dest)
    assert dest.exists()
    conn = sqlite3.connect(dest)
    count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    conn.close()
    assert count == 1


def test_events_and_disk(store):
    store.add_event("connected", summary="ok")
    with store._lock:
        n = store._conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    assert n == 1
    from wparchive.store import disk_usage_pct

    pct = disk_usage_pct(store.db_path.parent)
    assert 0 <= pct <= 100


def test_chat_list_and_messages(store):
    store.store_message(msg())
    store.store_message(msg(msg_id="m3", chat="15550001111@s.whatsapp.net",
                            chat_name="Bob"))
    chats = store.list_chats()
    assert len(chats) == 2
    page = store.chat_messages(chats[0]["id"])
    assert len(page) == 1


def test_search_count_matches_search(store):
    """search_count() must agree with search() for every filter combo."""
    store.store_message(msg(msg_id="c1", chat="120363@g.us", text="kedivar mavi"))
    store.store_message(msg(msg_id="c2", chat="120363@g.us", text="kedivar kirmizi",
                            sent_at="2026-12-13T09:00:00+00:00"))
    store.store_message(msg(msg_id="c3", chat="15550001111@s.whatsapp.net",
                            chat_name="Bob", text="kedivar yesil"))
    d = nz.normalize_deletion({"msg_id": "c2", "chat_jid": "120363@g.us"})
    store.apply_deletion(d)

    cases = [
        {},
        {"q": "kedivar"},
        {"chat": "120363@g.us"},
        {"chat": 1},
        {"sender": "Ali"},
        {"date_from": "2026-12-13T00:00:00+00:00"},
        {"date_to": "2026-12-13T23:59:59+00:00"},
        {"deleted": True},
        {"q": "kedivar", "chat": "120363@g.us", "deleted": False},
    ]
    for kw in cases:
        assert len(store.search(**kw)) == store.search_count(**kw), kw
    assert store.search_count(q="kedivar") == 3
    assert store.search_count(deleted=True) == 1
    # bad FTS syntax must also fall back instead of exploding
    assert store.search_count(q='"unclosed') == 0


def test_list_senders(store):
    store.store_message(msg(msg_id="s1", sender_jid="111@s.whatsapp.net",
                            sender_name="Ayse"))
    store.store_message(msg(msg_id="s2", sender_jid="111@s.whatsapp.net",
                            sender_name="Ayse"))
    store.store_message(msg(msg_id="s3", sender_jid="222@s.whatsapp.net",
                            sender_name="Bob"))
    senders = store.list_senders()
    assert [s["sender_jid"] for s in senders] == [
        "111@s.whatsapp.net", "222@s.whatsapp.net"
    ]
    assert senders[0]["n_messages"] == 2
    assert senders[0]["sender_name"] == "Ayse"
    assert store.list_senders(limit=1)[0]["sender_jid"] == "111@s.whatsapp.net"


def test_recent_order(store):
    store.store_message(msg(msg_id="r1", sent_at="2026-12-12T10:00:00+00:00"))
    store.store_message(msg(msg_id="r2", sent_at="2026-12-14T10:00:00+00:00"))
    store.store_message(msg(msg_id="r3", sent_at="2026-12-13T10:00:00+00:00"))
    rows = store.recent()
    assert [r["msg_id"] for r in rows] == ["r2", "r3", "r1"]
    assert rows[0]["chat_jid"] == "120363@g.us"
    assert rows[0]["chat_name"] == "Test Grubu"
    assert len(store.recent(limit=2)) == 2


def test_chat_messages_page_one_is_newest_block_ascending(store):
    """Page 1 must land on the NEWEST page_size messages, ascending inside the page."""
    for i in range(1, 8):  # message-1..7, oldest..newest
        store.store_message(msg(msg_id=f"m{i}",
                                sent_at=f"2026-12-14T10:0{i}:00+00:00"))
    page = store.chat_messages(1, page=1, page_size=3)
    assert [r["msg_id"] for r in page] == ["m5", "m6", "m7"]
    page2 = store.chat_messages(1, page=2, page_size=3)
    assert [r["msg_id"] for r in page2] == ["m2", "m3", "m4"]
    page3 = store.chat_messages(1, page=3, page_size=3)
    assert [r["msg_id"] for r in page3] == ["m1"]


def test_chat_messages_matches_legacy_offset_math(store):
    """The DESC-scan implementation must return exactly the rows the old
    COUNT+ASC+OFFSET formula returned, for every page (incl. out-of-range)."""
    for i in range(1, 13):
        store.store_message(msg(msg_id=f"x{i:02d}",
                                sent_at=f"2026-12-14T10:{i:02d}:00+00:00"))
    total, ps = 12, 5
    with store._lock:
        for page in range(1, 6):
            limit = max(0, total - (page - 1) * ps)
            offset = max(0, total - page * ps)
            legacy = [r["msg_id"] for r in store._conn.execute(
                "SELECT msg_id FROM messages WHERE chat_id = 1 "
                "ORDER BY sent_at ASC, id ASC LIMIT ? OFFSET ?",
                (min(ps, limit), offset),
            )]
            got = [r["msg_id"] for r in store.chat_messages(1, page=page, page_size=ps)]
            assert got == legacy, (page, got, legacy)


def test_chat_messages_pages_disjoint_and_ties_break_by_id(store):
    """Pages 1..N concatenated == every message exactly once, newest->oldest;
    equal sent_at values are ordered by id (same rule in every page)."""
    specs = [("a", "2026-12-14T10:00:00+00:00"),
             ("b", "2026-12-14T10:01:00+00:00"),
             ("c", "2026-12-14T10:01:00+00:00"),  # tie with b -> id decides
             ("d", "2026-12-14T10:02:00+00:00"),
             ("e", "2026-12-14T10:02:00+00:00"),  # tie with d
             ("f", "2026-12-14T10:03:00+00:00"),
             ("g", "2026-12-14T10:04:00+00:00"),
             ("h", "2026-12-14T10:05:00+00:00"),
             ("i", "2026-12-14T10:06:00+00:00")]
    for mid, sent_at in specs:
        store.store_message(msg(msg_id=mid, sent_at=sent_at))
    with store._lock:
        ids = {r["msg_id"]: r["id"] for r in store._conn.execute(
            "SELECT msg_id, id FROM messages WHERE chat_id = 1")}
    pages = [store.chat_messages(1, page=p, page_size=4) for p in (1, 2, 3, 4)]
    flat = [r["msg_id"] for page in pages for r in page]
    assert len(flat) == len(specs)                       # no dups, no gaps
    assert len(set(flat)) == len(specs)
    with store._lock:
        expected = [r["msg_id"] for r in store._conn.execute(
            "SELECT msg_id FROM messages WHERE chat_id = 1 "
            "ORDER BY sent_at DESC, id DESC")]
    # pages are ascending blocks walking back in time:
    # flat == the newest->oldest order chunked by page_size, each chunk reversed
    chunks = [list(reversed(expected[i:i + 4])) for i in range(0, len(expected), 4)]
    assert flat == [m for chunk in chunks for m in chunk]
    # tie c (inserted after b, higher id) is newer than b:
    # descending order c-then-b, ascending display b-then-c
    assert ids["c"] > ids["b"]
    assert flat.index("b") < flat.index("c")
    # page beyond the end: empty (matches legacy clamp behaviour)
    assert [r["msg_id"] for r in pages[3]] == []


def test_deleted_time_index_serves_deleted_search(store):
    """idx_messages_deleted_time must exist and let 'is_deleted = ?' searches
    keep ORDER BY sent_at without a temporary sort."""
    names = {r["name"] for r in store._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='messages'")}
    assert "idx_messages_deleted_time" in names
    plan = store._conn.execute(
        "EXPLAIN QUERY PLAN SELECT msg_id FROM messages "
        "WHERE is_deleted = ? ORDER BY sent_at DESC LIMIT 50", (0,),
    ).fetchall()
    detail = " ".join(r[3] for r in plan)
    assert "idx_messages_deleted_time" in detail
    assert "TEMP B-TREE" not in detail


def test_search_count_matches_search_extended(store):
    """Extra filter combos (q + chat + dates) also agree between the two
    implementations sharing _compile_search_clauses."""
    store.store_message(msg(msg_id="e1", chat="120363@g.us", text="kedivar mavi",
                            sent_at="2026-12-12T09:00:00+00:00"))
    store.store_message(msg(msg_id="e2", chat="120363@g.us", text="kedivar kirmizi",
                            sent_at="2026-12-14T09:00:00+00:00"))
    store.store_message(msg(msg_id="e3", chat="15550001111@s.whatsapp.net",
                            chat_name="Bob", text="kedivar yesil",
                            sent_at="2026-12-14T11:00:00+00:00"))
    cases = [
        {"q": "kedivar", "chat": "120363@g.us",
         "date_from": "2026-12-13T00:00:00+00:00"},
        {"q": "kedivar", "chat": 1, "deleted": False},
        {"sender": "Ali", "date_to": "2026-12-13T23:59:59+00:00"},
    ]
    for kw in cases:
        assert len(store.search(**kw)) == store.search_count(**kw), kw


def test_store_messages_batch_order_and_merge(store):
    batch = [
        msg(msg_id="b1", text="birinci", chat="1203630001@g.us"),
        msg(msg_id="b1", text=None, kind="other", chat="1203630001@g.us"),
        msg(msg_id="b2", text="ikinci", chat="1203630001@g.us"),
        msg(msg_id="b3", text="başka sohbet", chat="15550001111@s.whatsapp.net",
            chat_name="Bob"),
    ]
    ids = store.store_messages(batch)
    assert len(ids) == 4
    assert all(i > 0 for i in ids)
    assert ids[0] == ids[1]                      # duplicate merged into same row
    assert len({ids[0], ids[2], ids[3]}) == 3
    assert store.count_messages() == 3
    assert store.count_chats() == 2
    assert store.search(q="birinci")[0]["text"] == "birinci"
    assert store.store_messages([]) == []


def test_store_messages_fallback_isolates_bad_row(store, monkeypatch):
    original = store._store_message_tx

    def flaky(conn, m, media_sha256=None, chat_cache=None):
        if m.msg_id == "bad":
            raise sqlite3.OperationalError("boom")
        return original(conn, m, media_sha256, chat_cache)

    monkeypatch.setattr(store, "_store_message_tx", flaky)
    ids = store.store_messages([
        msg(msg_id="ok1", text="iyi birinci"),
        msg(msg_id="bad", text="bozuk"),
        msg(msg_id="ok2", text="iyi ikinci"),
    ])
    assert ids[0] > 0 and ids[1] == 0 and ids[2] > 0
    assert store.count_messages() == 2
    assert len(store.search(q="iyi")) == 2


def test_store_date_range_and_media_stats(store):
    assert store.earliest_message_sent_at() is None
    assert store.message_date_range() == (None, None)
    store.store_messages([
        msg(msg_id="d1", sent_at="2026-12-10T08:00:00+00:00"),
        msg(msg_id="d2", sent_at="2026-12-20T08:00:00+00:00"),
    ])
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "d1", "chat_jid": "120363@g.us"}))
    store.upsert_media({
        "sha256": "c" * 64, "path": "/tmp/c.webp", "mime": "image/webp",
        "orig_size": 100, "stored_size": 40, "compressed": 1,
    })
    assert store.earliest_message_sent_at() == "2026-12-10T08:00:00+00:00"
    assert store.message_date_range() == (
        "2026-12-10T08:00:00+00:00", "2026-12-20T08:00:00+00:00",
    )
    assert store.count_deleted() == 1
    assert store.media_stats() == {
        "count": 1, "orig_bytes": 100, "stored_bytes": 40,
    }


def test_migration_drops_redundant_deleted_index(tmp_path):
    from wparchive.store import Store

    path = tmp_path / "mig.sqlite"
    s1 = Store(path)
    s1._conn.execute("CREATE INDEX idx_messages_deleted ON messages(is_deleted)")
    s1._conn.commit()
    s1.close()

    s2 = Store(path)
    try:
        names = {r["name"] for r in s2._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='messages'")}
        assert "idx_messages_deleted" not in names
        assert "idx_messages_deleted_time" in names
    finally:
        s2.close()


def test_search_fallback_like_respects_filters_and_escapes(store):
    """FTS syntax errors fall back to LIKE without losing filter params."""
    store.store_message(msg(msg_id="f1", chat="120363@g.us", sender_name="Ali",
                            text='bir " tirnak %_deger'))
    store.store_message(msg(msg_id="f2", chat="120363@g.us", sender_name="Veli",
                            text='iki " tirnak'))
    store.store_message(msg(msg_id="f3", chat="15550001111@s.whatsapp.net",
                            sender_name="Ali", text='uc " tirnak'))

    # A lone quote breaks the FTS query and forces the LIKE fallback.
    rows = store.search(q='"', chat="120363@g.us")
    assert {r["msg_id"] for r in rows} == {"f1", "f2"}
    assert store.search_count(q='"', chat="120363@g.us") == 2

    rows = store.search(q='"', sender="Veli")
    assert [r["msg_id"] for r in rows] == ["f2"]
    assert store.search_count(q='"', sender="Veli") == 1

    rows = store.search(q='"', chat="120363@g.us", sender="Ali")
    assert [r["msg_id"] for r in rows] == ["f1"]
    assert store.search_count(q='"', chat="120363@g.us", sender="Ali") == 1

    # LIKE wildcards in the query are literal.
    assert [r["msg_id"] for r in store.search(q='%_deger')] == ["f1"]
    assert store.search_count(q='%_deger') == 1


def test_store_messages_batch_updates_cached_chat_name(store):
    batch = [
        msg(msg_id="n1", chat="1203630002@g.us", chat_name=None, text="ilk"),
        msg(msg_id="n2", chat="1203630002@g.us", chat_name="Sonradan Gelen Ad", text="ikinci"),
    ]
    assert all(i > 0 for i in store.store_messages(batch))
    chat = next(c for c in store.list_chats() if c["jid"] == "1203630002@g.us")
    assert chat["name"] == "Sonradan Gelen Ad"


def test_search_message_kind_and_has_media_filters(store):
    batch = [
        msg(msg_id="mk-text", text="metin mesaj", sent_at="2026-12-14T10:00:01+00:00"),
        msg(msg_id="mk-audio", kind="audio", text=None, sent_at="2026-12-14T10:00:02+00:00"),
        msg(msg_id="mk-doc", kind="document", text=None, sent_at="2026-12-14T10:00:03+00:00"),
        msg(msg_id="mk-img", kind="image", text=None, sent_at="2026-12-14T10:00:04+00:00"),
        msg(msg_id="mk-vid", kind="video", text=None, sent_at="2026-12-14T10:00:05+00:00"),
        msg(msg_id="mk-stk", kind="sticker", text=None, sent_at="2026-12-14T10:00:06+00:00"),
    ]
    ids = store.store_messages(batch)
    assert all(ids)
    sha = "b" * 64
    store.upsert_media({
        "sha256": sha, "path": "/tmp/b.ogg", "mime": "audio/ogg",
        "orig_size": 10, "stored_size": 8, "compressed": 1,
    })
    store.set_media_sha256(1, "mk-audio", sha)

    def ids_for(**kw):
        rows = store.search(**kw)
        assert store.search_count(**kw) == len(rows), kw
        return {r["msg_id"] for r in rows}

    assert ids_for(msg_kind="text") == {"mk-text"}
    assert ids_for(msg_kind="audio") == {"mk-audio"}
    assert ids_for(msg_kind="document") == {"mk-doc"}
    assert ids_for(msg_kind="media") == {"mk-img", "mk-vid", "mk-stk"}
    assert ids_for(has_media=True) == {"mk-audio"}
    assert ids_for(has_media=False) == {"mk-text", "mk-doc", "mk-img", "mk-vid", "mk-stk"}
    assert ids_for(msg_kind="media", has_media=False) == {"mk-img", "mk-vid", "mk-stk"}
    assert [r["msg_id"] for r in store.recent(msg_kind="audio")] == ["mk-audio"]
    assert [r["msg_id"] for r in store.chat_messages(1, msg_kind="media")] == [
        "mk-img", "mk-vid", "mk-stk",
    ]
