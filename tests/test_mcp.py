from __future__ import annotations

import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wparchive import normalize as nz
from wparchive.mcp_server import create_mcp_server

EXPECTED_TOOLS = {
    "wparchive_search_messages",
    "wparchive_recent_messages",
    "wparchive_list_chats",
    "wparchive_get_chat_messages",
    "wparchive_get_message",
    "wparchive_get_media",
    "wparchive_list_senders",
    "wparchive_stats",
}


def _seed(store):
    sha = "a" * 64
    store.store_message(nz.normalize_message({
        "msg_id": "m1", "chat_jid": "1203630001@g.us", "chat_name": "Grup",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00", "kind": "image",
        "caption": "kedi fotoğrafı",
    }))
    store.upsert_media({
        "sha256": sha, "path": "/tmp/not-there.webp", "mime": "image/webp",
        "orig_size": 100, "stored_size": 70, "compressed": 1,
    })
    store.set_media_sha256(1, "m1", sha)
    store.store_message(nz.normalize_message({
        "msg_id": "m2", "chat_jid": "1203630001@g.us", "chat_name": "Grup",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-14T11:00:00+00:00", "kind": "text",
        "text": "silinen kedi mesajı",
    }))
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "m2", "chat_jid": "1203630001@g.us"}))
    return sha


def _call_tool(server, name, arguments=None):
    return asyncio.run(server.call_tool(name, arguments or {}))


def _payload(result) -> dict:
    assert not result.is_error, result
    assert result.structured_content is not None
    return result.structured_content


def test_mcp_lists_only_readonly_tools(cfg, store):
    _seed(store)
    server = create_mcp_server(store, cfg)
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False
        assert t.annotations.open_world_hint is False
        assert t.description and t.description.strip()


def test_mcp_search_and_filters(cfg, store):
    _seed(store)
    server = create_mcp_server(store, cfg)

    result = _call_tool(server, "wparchive_search_messages", {"q": "kedi"})
    data = _payload(result)
    assert data["total"] == 2 and data["count"] == 2
    assert len(result.content) >= 1
    assert json.loads(result.content[0].text)["total"] == 2
    assert all("raw_json" not in r for r in data["results"])

    data = _payload(_call_tool(
        server, "wparchive_search_messages", {"q": "kedi", "deleted": True}))
    assert data["total"] == 1
    assert data["results"][0]["msg_id"] == "m2"
    assert data["results"][0]["is_deleted"] == 1

    data = _payload(_call_tool(
        server, "wparchive_search_messages",
        {"date_from": "2026-12-14", "date_to": "2026-12-14", "kind": "group"}))
    assert data["total"] == 2

    data = _payload(_call_tool(
        server, "wparchive_recent_messages", {"limit": 1}))
    assert data["count"] == 1 and data["results"][0]["msg_id"] == "m2"


def test_mcp_chats_messages_senders_stats_media(cfg, store):
    sha = _seed(store)
    server = create_mcp_server(store, cfg)

    chats = _payload(_call_tool(server, "wparchive_list_chats"))
    assert chats["count"] == 1
    chat_id = chats["chats"][0]["id"]
    assert chats["chats"][0]["name"] == "Grup"

    msgs = _payload(_call_tool(
        server, "wparchive_get_chat_messages", {"chat_id": chat_id, "page_size": 1}))
    assert msgs["chat"]["id"] == chat_id and msgs["count"] == 1
    assert msgs["messages"][0]["msg_id"] == "m2"   # newest page

    msg = _payload(_call_tool(
        server, "wparchive_get_message", {"chat_id": chat_id, "msg_id": "m1"}))
    assert msg["media_sha256"] == sha
    assert msg["media"]["exists"] is False

    media = _payload(_call_tool(
        server, "wparchive_get_media", {"sha256": sha}))
    assert media["sha256"] == sha and media["mime"] == "image/webp"
    assert media["exists"] is False

    senders = _payload(_call_tool(server, "wparchive_list_senders"))
    assert senders["count"] == 1 and senders["senders"][0]["n_messages"] == 2

    stats = _payload(_call_tool(server, "wparchive_stats"))
    assert stats["messages"] == 2
    assert stats["chats"] == 1
    assert stats["deleted_messages"] == 1
    assert stats["media"]["count"] == 1
    assert stats["media"]["orig_bytes"] == 100


def test_mcp_tool_errors_are_actionable(cfg, store):
    _seed(store)
    server = create_mcp_server(store, cfg)

    with pytest.raises(ToolError, match="wparchive_list_chats"):
        _call_tool(server, "wparchive_get_chat_messages", {"chat_id": 999})

    with pytest.raises(ToolError, match="not found"):
        _call_tool(server, "wparchive_get_message",
                   {"chat_id": 1, "msg_id": "missing"})

    with pytest.raises(ToolError, match="not found"):
        _call_tool(server, "wparchive_get_media", {"sha256": "f" * 64})


def test_mcp_does_not_write_database(cfg, store):
    _seed(store)
    server = create_mcp_server(store, cfg)
    before = store.count_messages(), store.count_chats(), store.count_deleted()
    for name, args in (
        ("wparchive_search_messages", {"q": "kedi"}),
        ("wparchive_list_chats", {}),
        ("wparchive_get_chat_messages", {"chat_id": 1}),
        ("wparchive_recent_messages", {}),
        ("wparchive_list_senders", {}),
        ("wparchive_stats", {}),
    ):
        _call_tool(server, name, args)
    assert (store.count_messages(), store.count_chats(), store.count_deleted()) == before


def test_mcp_message_kind_and_has_media_filters(cfg, store):
    _seed(store)
    server = create_mcp_server(store, cfg)

    data = _payload(_call_tool(server, "wparchive_search_messages", {"msg_kind": "media"}))
    assert data["total"] == 1 and data["results"][0]["msg_id"] == "m1"
    data = _payload(_call_tool(server, "wparchive_search_messages", {"msg_kind": "text"}))
    assert data["total"] == 1 and data["results"][0]["msg_id"] == "m2"
    data = _payload(_call_tool(
        server, "wparchive_search_messages", {"msg_kind": "image", "has_media": True}))
    assert data["total"] == 1 and data["results"][0]["msg_id"] == "m1"
    data = _payload(_call_tool(
        server, "wparchive_search_messages", {"has_media": False}))
    assert data["total"] == 1 and data["results"][0]["msg_id"] == "m2"

    data = _payload(_call_tool(
        server, "wparchive_recent_messages", {"msg_kind": "media"}))
    assert data["count"] == 1 and data["results"][0]["msg_id"] == "m1"
    data = _payload(_call_tool(
        server, "wparchive_get_chat_messages",
        {"chat_id": 1, "msg_kind": "text"}))
    assert [m["msg_id"] for m in data["messages"]] == ["m2"]
