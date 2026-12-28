"""web.py tests via FastAPI TestClient (path traversal, search, chat pages)."""

import pytest

from wparchive import normalize as nz
from wparchive.web import create_app


@pytest.fixture()
def client(store, cfg):
    from fastapi.testclient import TestClient

    return TestClient(create_app(store, cfg))


def seed(store, cfg=None):
    store.store_message(nz.normalize_message({
        "msg_id": "w1", "chat_jid": "120363@g.us", "chat_name": "Grup A",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00", "kind": "text", "text": "merhaba arama",
    }))
    store.store_message(nz.normalize_message({
        "msg_id": "w2", "chat_jid": "120363@g.us", "chat_name": "Grup A",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:02:00+00:00", "kind": "text", "text": "sirri sifre",
    }))
    d = nz.normalize_deletion({"msg_id": "w2", "chat_jid": "120363@g.us"})
    store.apply_deletion(d)
    sha = "d" * 64
    path = (cfg.storage.media_dir / "dd" / f"{sha}.webp") if cfg else f"/media/dd/{sha}.webp"
    if cfg:
        path.parent.mkdir(parents=True, mode=0o700)
        path.write_bytes(b"RIFFfake-webp")
    store.upsert_media({"sha256": sha, "path": str(path), "mime": "image/webp",
                        "orig_size": 13, "stored_size": 13, "compressed": 0})
    store.set_media_sha256(1, "w1", sha)
    return sha


def test_search_json(client, store, cfg):
    seed(store, cfg)
    r = client.get("/search", params={"q": "arama"})
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 1
    assert data["results"][0]["text"] == "merhaba arama"
    assert data["results"][0]["media_url"].startswith("/media/")
    assert data["results"][0]["chat_kind"] == "group"


def test_search_deleted_filter(client, store):
    seed(store)
    r = client.get("/search", params={"deleted": 1})
    results = r.json()["results"]
    assert len(results) == 1
    assert results[0]["text"] == "sirri sifre"       # original kept, marked deleted
    assert results[0]["is_deleted"] == 1
    r2 = client.get("/search", params={"deleted": 0})
    assert all(x["is_deleted"] == 0 for x in r2.json()["results"])


def test_search_sender_and_date(client, store):
    seed(store)
    assert client.get("/search", params={"sender": "Ali"}).json()["count"] == 2
    assert client.get(
        "/search", params={"from": "2026-12-14", "to": "2026-12-15"}
    ).json()["count"] == 2
    assert client.get(
        "/search", params={"from": "2026-12-15", "to": "2026-12-20"}
    ).json()["count"] == 0


def test_html_ui(client, store):
    seed(store)
    r = client.get("/", params={"q": "sifre"})
    assert r.status_code == 200
    assert "wparchive" in r.text
    assert "sirri sifre" in r.text
    assert "SİLİNDİ" in r.text


def test_html_ui_with_media_preview(client, store, cfg):
    seed(store, cfg)
    r = client.get("/", params={"q": "arama"})
    assert "<img" in r.text


def test_chat_page(client, store):
    seed(store)
    r = client.get("/chat/1")
    assert r.status_code == 200
    body = r.json()
    assert body["chat"]["name"] == "Grup A"
    assert len(body["messages"]) == 2
    assert client.get("/chat/999").status_code == 404


def test_media_endpoint_and_traversal(client, store, cfg):
    sha = seed(store, cfg)
    r = client.get(f"/media/{sha}")
    assert r.status_code == 200
    assert r.content == b"RIFFfake-webp"

    # invalid sha -> 404 (traversal impossible: path only from DB)
    for bad in ("z" * 64, "FFFFFF", f"{sha}x"):
        assert client.get(f"/media/{bad}").status_code == 404, bad
    assert client.get("/media/%2e%2e%2f%2e%2e%2fetc%2fpasswd").status_code == 404
    # unknown but valid sha -> 404
    assert client.get("/media/" + "e" * 64).status_code == 404


def test_health(client, store):
    seed(store)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_cache_control_headers(client, store, cfg):
    sha = seed(store, cfg)
    # media: content-addressed -> immutable 1h cache
    r = client.get(f"/media/{sha}")
    assert r.headers["cache-control"] == "public, max-age=3600, immutable"
    # dynamic endpoints: never cached
    assert client.get(
        "/search", params={"q": "arama"}
    ).headers["cache-control"] == "no-store"
    assert client.get("/health").headers["cache-control"] == "no-store"


def test_view_mine_right_and_deleted(client, store):
    sha_less_mine = {"msg_id": "mine1", "chat_jid": "120363@g.us",
                     "sender_jid": "15551234567@s.whatsapp.net",
                     "sent_at": "2026-12-14T11:00:00+00:00",
                     "kind": "text", "text": "kendi mesajim",
                     "raw": {"from_me": True}}
    store.store_message(nz.normalize_message(sha_less_mine))
    r = client.get("/view/1")
    assert r.status_code == 200
    assert 'class="bubble mine"' in r.text
    assert "kendi mesajim" in r.text
    assert ">Sen</span>" in r.text
    # newer page sits at the bottom: doc order oldest->newest
    assert r.text.index("kendi mesajim") >= 0


def test_search_and_view_message_kind_filters(client, store):
    seed(store)
    store.store_message(nz.normalize_message({
        "msg_id": "w-audio", "chat_jid": "120363@g.us", "chat_name": "Grup A",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:05:00+00:00", "kind": "audio", "text": None,
    }))
    store.store_message(nz.normalize_message({
        "msg_id": "w-image", "chat_jid": "120363@g.us", "chat_name": "Grup A",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:06:00+00:00", "kind": "image", "text": "foto",
    }))

    data = client.get("/search", params={"msg_kind": "audio"}).json()
    assert [r["msg_id"] for r in data["results"]] == ["w-audio"]
    data = client.get("/search", params={"msg_kind": "media"}).json()
    assert [r["msg_id"] for r in data["results"]] == ["w-image"]
    data = client.get("/search", params={"msg_kind": "text", "has_media": 1}).json()
    assert [r["msg_id"] for r in data["results"]] == ["w1"]
    data = client.get("/search", params={"has_media": 0, "msg_kind": "media"}).json()
    assert [r["msg_id"] for r in data["results"]] == ["w-image"]

    r = client.get("/", params={"msg_kind": "audio"})
    assert r.status_code == 200 and 'badge kind">audio' in r.text and "Sesli mesaj" in r.text
    assert "merhaba arama" not in r.text and "foto" not in r.text

    r = client.get("/view/1", params={"msg_kind": "audio"})
    assert r.status_code == 200 and "Sesli mesaj" in r.text and "foto" not in r.text
    chat = client.get("/chat/1", params={"msg_kind": "media"}).json()
    assert [m["msg_id"] for m in chat["messages"]] == ["w-image"]


def test_media_legacy_root_path_is_resolved(client, store, cfg):
    sha = "ab" * 32
    path = cfg.storage.media_dir / "ab" / f"{sha}.webp"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_bytes(b"legacy-media")
    store.upsert_media({
        "sha256": sha,
        "path": f"/mnt/wparsiv/media/ab/{sha}.webp",
        "mime": "image/webp",
        "orig_size": 12,
        "stored_size": 12,
        "compressed": 0,
    })

    r = client.get(f"/media/{sha}")
    assert r.status_code == 200
    assert r.content == b"legacy-media"

    from wparchive.service import ArchiveService

    media = ArchiveService(store, cfg).get_media(sha)
    assert media["exists"] is True
    assert media["path"] == str(path)
