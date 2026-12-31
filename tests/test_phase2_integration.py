"""Phase-2 integration: ask/briefings/profiles wired into MCP, CLI and web.

End-to-end over a temp store/config (semantic disabled so nothing tries to
start an embedding server):

- MCP: 27 read-only tools incl. the five new ones, structured payloads for
  every new tool, structured {error, code, fix} ToolErrors and the read-only
  guarantee (no sidecar or storage-root file is created by any call).
- CLI: ask/briefing/profile JSON + human output, rc1 stderr errors, and
  briefing --save creating only the briefings sidecar.
- Web: /ask, /briefing and /profile/* JSON endpoints with 400 errors, and
  the pre-existing routes staying unshadowed.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from wparchive import normalize as nz
from wparchive.__main__ import main
from wparchive.config import ensure_dirs, load_config
from wparchive.mcp_server import create_mcp_server
from wparchive.store import Store

DAY = "2026-12-29"  # Tuesday, Europe/Istanbul (UTC+3 fixed)

NEW_TOOLS = {
    "wparchive_ask",
    "wparchive_briefing",
    "wparchive_person_profile",
    "wparchive_chat_profile",
    "wparchive_topic_timeline",
}


def make_env(tmp_path: Path):
    conf = tmp_path / "config.toml"
    conf.write_text(
        f'[storage]\nroot = "{tmp_path / "root"}"\n[semantic]\nenabled = false\n',
        encoding="utf-8",
    )
    cfg = load_config(conf)
    ensure_dirs(cfg)
    return conf, cfg


def seed(store):
    """One group chat: Ali asks about an exam, Ayşe answers, one deletion."""
    store.store_message(nz.normalize_message({
        "msg_id": "m1", "chat_jid": "1203630001@g.us", "chat_name": "Arkadaslar",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-29T09:00:00+00:00", "kind": "text",
        "text": "sınav saat 10:00",
    }))
    store.store_message(nz.normalize_message({
        "msg_id": "m2", "chat_jid": "1203630001@g.us", "chat_name": "Arkadaslar",
        "sender_jid": "15551234568@s.whatsapp.net", "sender_name": "Ayşe",
        "sent_at": "2026-12-29T10:00:00+00:00", "kind": "text",
        "text": "kedi bahçede",
    }))
    store.store_message(nz.normalize_message({
        "msg_id": "m3", "chat_jid": "1203630001@g.us", "chat_name": "Arkadaslar",
        "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
        "sent_at": "2026-12-29T11:00:00+00:00", "kind": "text",
        "text": "silinen kedi mesajı",
    }))
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "m3", "chat_jid": "1203630001@g.us"}))


@pytest.fixture()
def env(tmp_path):
    conf, cfg = make_env(tmp_path)
    store = Store(cfg.storage.db_path)
    seed(store)
    yield conf, cfg, store
    store.close()


# ----------------------------------------------------------------------
# MCP
# ----------------------------------------------------------------------


def _call_tool(server, name, arguments=None):
    return asyncio.run(server.call_tool(name, arguments or {}))


def _payload(result) -> dict:
    assert not result.is_error, result
    assert result.structured_content is not None
    return result.structured_content


def _error_payload(exc: ToolError) -> dict:
    """The structured {error, code, fix} JSON after the SDK prefix."""
    text = str(exc)
    return json.loads(text[text.index("{"):])


def test_mcp_lists_27_tools_with_new_phase2_tools(env):
    _conf, cfg, store = env
    server = create_mcp_server(store, cfg)
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert len(tools) == 27
    assert NEW_TOOLS <= names
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False
        assert t.annotations.idempotent_hint is True
        assert t.annotations.open_world_hint is False
        assert t.description and t.description.strip()
    by_name = {t.name: t for t in tools}
    assert by_name["wparchive_ask"].input_schema["required"] == ["question"]
    assert by_name["wparchive_person_profile"].input_schema["required"] == [
        "sender_query"]
    assert by_name["wparchive_chat_profile"].input_schema["required"] == [
        "chat_query"]
    assert by_name["wparchive_topic_timeline"].input_schema["required"] == [
        "keywords"]
    assert by_name["wparchive_briefing"].input_schema.get("required", []) == []


def test_mcp_ask_structured_answer_evidence_and_deleted_flag(env):
    _conf, cfg, store = env
    server = create_mcp_server(store, cfg)

    result = _call_tool(server, "wparchive_ask", {"question": "kedi"})
    data = _payload(result)
    assert set(data) >= {
        "question", "mode", "methods", "interpretation", "answer",
        "evidence", "counts", "notes",
    }
    assert data["counts"]["total_matches"] == 1  # deleted m3 excluded by default
    assert [ev["msg_id"] for ev in data["evidence"]] == ["m2"]
    assert "kedi bahçede" in data["answer"]
    # text block mirrors the structured payload for text-only clients
    assert json.loads(result.content[0].text) == data

    data = _payload(_call_tool(server, "wparchive_ask",
                               {"question": "kedi", "include_deleted": True}))
    assert data["counts"]["total_matches"] == 2
    assert {ev["msg_id"] for ev in data["evidence"]} == {"m2", "m3"}

    data = _payload(_call_tool(server, "wparchive_ask",
                               {"question": "sınav", "max_evidence": 20}))
    assert data["counts"]["evidence_limit"] == 20
    assert data["evidence"][0]["sender_name"] == "Ali"


def test_mcp_briefing_daily_and_weekly(env):
    _conf, cfg, store = env
    server = create_mcp_server(store, cfg)

    data = _payload(_call_tool(server, "wparchive_briefing",
                               {"period": "daily", "date": DAY}))
    assert data["kind"] == "briefing" and data["period"] == "daily"
    assert data["date"] == DAY
    assert data["range"]["days"] == 1
    assert data["messages"]["total"] == 3
    assert data["messages"]["deleted"] == 1
    assert data["chats"][0]["chat"] == "Arkadaslar"
    assert {s["sender"] for s in data["senders"]} == {"Ali", "Ayşe"}
    assert isinstance(data["warnings"], list)
    # read-only: build only, never saved
    assert not (cfg.storage.root / "briefings" / "briefings.sqlite").exists()

    data = _payload(_call_tool(server, "wparchive_briefing",
                               {"period": "weekly", "date": "2026-12-30"}))
    assert data["period"] == "weekly" and data["range"]["days"] == 7


def test_mcp_person_chat_topic_profiles(env):
    _conf, cfg, store = env
    server = create_mcp_server(store, cfg)

    data = _payload(_call_tool(server, "wparchive_person_profile",
                               {"sender_query": "Ayşe", "limit": 10}))
    assert data["kind"] == "person"
    assert data["sender"]["name"] == "Ayşe"
    assert data["sender"]["verified"] is True
    assert data["stats"]["messages"] == 1
    assert data["stats"]["timeline_events"] == 1
    assert data["timeline"][0]["msg_id"] == "m2"

    data = _payload(_call_tool(server, "wparchive_chat_profile",
                               {"chat_query": "Arkadaslar", "limit": 10}))
    assert data["kind"] == "chat"
    assert data["chat"]["name"] == "Arkadaslar"
    assert data["stats"]["messages"] == 3
    assert data["stats"]["deleted"] == 1
    assert {p["sender"] for p in data["participants"]} == {"Ali", "Ayşe"}

    data = _payload(_call_tool(server, "wparchive_topic_timeline",
                               {"keywords": "sınav"}))
    assert data["kind"] == "topic"
    assert data["stats"]["total"] == 1
    assert data["timeline"][0]["msg_id"] == "m1"
    assert "snippet" in data["timeline"][0]

    # list keywords are AND-combined; unknown topics come back empty, not raising
    data = _payload(_call_tool(server, "wparchive_topic_timeline",
                               {"keywords": ["sınav", "saat"]}))
    assert data["stats"]["total"] == 1
    data = _payload(_call_tool(server, "wparchive_topic_timeline",
                               {"keywords": "olmayan konu xyz"}))
    assert data["stats"]["total"] == 0 and data["timeline"] == []


def test_mcp_new_tools_structured_errors(env):
    _conf, cfg, store = env
    server = create_mcp_server(store, cfg)

    cases = [
        ("wparchive_ask", {"question": "   "}, "empty_question",
         "question must not be empty"),
        ("wparchive_person_profile", {"sender_query": "zeynep"},
         "sender_not_found", "no archived sender matches"),
        ("wparchive_person_profile", {"sender_query": "  "}, "empty_query",
         "sender query must not be empty"),
        ("wparchive_chat_profile", {"chat_query": "olmayan sohbet xyz"},
         "chat_not_found", "no archived chat matches"),
        ("wparchive_briefing", {"period": "daily", "date": "31/12/2026"},
         "invalid_params", "invalid briefing date"),
        ("wparchive_topic_timeline", {"keywords": "   "}, "empty_query",
         "topic keywords must not be empty"),
    ]
    for name, args, code, message in cases:
        with pytest.raises(ToolError) as exc_info:
            _call_tool(server, name, args)
        payload = _error_payload(exc_info.value)
        assert payload["code"] == code, (name, payload)
        assert message in payload["error"]
        assert payload["fix"]

    # a truly empty required string is rejected at schema-validation level
    with pytest.raises(ToolError):
        _call_tool(server, "wparchive_person_profile", {"sender_query": ""})
    with pytest.raises(ToolError):
        _call_tool(server, "wparchive_ask", {"question": ""})


def test_mcp_new_tools_are_read_only_no_sidecars_created(env):
    _conf, cfg, store = env

    def snapshot(root: Path) -> set[str]:
        return sorted(str(p.relative_to(root)) for p in root.rglob("*"))

    root = cfg.storage.root
    before_files = snapshot(root)
    before_counts = (
        store.count_messages(), store.count_chats(), store.count_deleted())

    server = create_mcp_server(store, cfg)
    calls = [
        ("wparchive_ask", {"question": "kedi"}),
        ("wparchive_ask", {"question": "  "}),  # error path
        ("wparchive_briefing", {"period": "daily", "date": DAY}),
        ("wparchive_briefing", {"period": "weekly", "date": "2026-12-30"}),
        ("wparchive_person_profile", {"sender_query": "Ali"}),
        ("wparchive_person_profile", {"sender_query": "zeynep"}),  # error path
        ("wparchive_chat_profile", {"chat_query": "Arkadaslar"}),
        ("wparchive_topic_timeline", {"keywords": ["sınav", "saat"]}),
    ]
    for name, args in calls:
        try:
            _call_tool(server, name, args)
        except ToolError:
            pass  # deliberate error paths must not write either

    assert snapshot(root) == before_files
    assert (store.count_messages(), store.count_chats(),
            store.count_deleted()) == before_counts
    assert not (root / "briefings").exists()
    assert not (root / "tasks" / "tasks.sqlite").exists()
    assert not (root / "extract" / "text.sqlite").exists()


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


def test_cli_ask_json_human_and_errors(env, capsys):
    conf, _cfg, _store = env

    assert main(["-c", str(conf), "ask", "kedi", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["total_matches"] == 1
    assert data["evidence"][0]["msg_id"] == "m2"
    assert "kedi bahçede" in data["answer"]

    assert main(["-c", str(conf), "ask", "kedi"]) == 0
    out = capsys.readouterr().out
    assert "kedi bahçede" in out and "kanıt" in out

    # --deleted 1 keeps deleted originals eligible
    assert main(["-c", str(conf), "ask", "kedi", "--deleted", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["total_matches"] == 2

    # filters: sender + evidence cap
    assert main(["-c", str(conf), "ask", "kedi", "--sender", "Ayşe",
                 "--max-evidence", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["evidence_limit"] == 1
    assert data["evidence"][0]["sender_name"] == "Ayşe"

    assert main(["-c", str(conf), "ask", "   "]) == 1
    assert "question must not be empty" in capsys.readouterr().err


def test_cli_briefing_json_human_save_and_errors(env, capsys):
    from types import SimpleNamespace

    from wparchive.briefings import load_briefings

    conf, cfg, _store = env

    assert main(["-c", str(conf), "briefing", "daily", "--date", DAY,
                 "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "briefing" and data["messages"]["total"] == 3
    assert "saved" not in data

    assert main(["-c", str(conf), "briefing", "--date", DAY]) == 0
    out = capsys.readouterr().out
    assert "GÜNLÜK BRIEFING" in out and "Mesajlar: 3 mesaj" in out

    # --save writes (only) the briefings sidecar; re-saving upserts
    sidecar = cfg.storage.root / "briefings" / "briefings.sqlite"
    assert main(["-c", str(conf), "briefing", "--date", DAY, "--save",
                 "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["saved"]["path"] == str(sidecar)
    assert sidecar.is_file()
    assert main(["-c", str(conf), "briefing", "--date", DAY, "--save"]) == 0
    assert "kaydedildi" in capsys.readouterr().out
    stored = load_briefings(SimpleNamespace(cfg=cfg))
    assert len(stored) == 1 and stored[0]["period"] == "daily"

    assert main(["-c", str(conf), "briefing", "--date", "31/12/2026"]) == 1
    assert "invalid briefing date" in capsys.readouterr().err

    assert main(["-c", str(conf), "briefing", "weekly", "--date", DAY,
                 "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["range"]["days"] == 7


def test_cli_profile_person_chat_topic_and_errors(env, capsys):
    conf, _cfg, _store = env

    assert main(["-c", str(conf), "profile", "person", "Ayşe", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "person" and data["stats"]["messages"] == 1

    assert main(["-c", str(conf), "profile", "person", "Ayşe", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "KİŞİ PROFİLİ: Ayşe" in out and "kedi bahçede" in out

    assert main(["-c", str(conf), "profile", "chat", "Arkadaslar",
                 "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "chat" and data["stats"]["participants"] == 2

    assert main(["-c", str(conf), "profile", "chat", "Arkadaslar"]) == 0
    assert "SOHBET PROFİLİ" in capsys.readouterr().out

    assert main(["-c", str(conf), "profile", "topic", "sınav", "saat",
                 "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "topic" and data["stats"]["total"] == 1

    assert main(["-c", str(conf), "profile", "topic", "kedi"]) == 0
    out = capsys.readouterr().out
    assert 'KONU ZAMAN ÇİZELGESİ: "kedi"' in out and "kedi bahçede" in out

    assert main(["-c", str(conf), "profile", "person", "zeynep"]) == 1
    assert "no archived sender matches" in capsys.readouterr().err
    assert main(["-c", str(conf), "profile", "chat", "olmayan xyz"]) == 1
    assert "no archived chat matches" in capsys.readouterr().err
    assert main(["-c", str(conf), "profile", "person", "  "]) == 1
    assert "sender query must not be empty" in capsys.readouterr().err
    assert main(["-c", str(conf), "profile", "topic", "  "]) == 1
    assert "topic keywords must not be empty" in capsys.readouterr().err


# ----------------------------------------------------------------------
# Web
# ----------------------------------------------------------------------


@pytest.fixture()
def client(env):
    from fastapi.testclient import TestClient

    from wparchive.web import create_app

    _conf, cfg, store = env
    return TestClient(create_app(store, cfg))


def test_web_ask_endpoint(client):
    r = client.get("/ask", params={"question": "kedi"})
    assert r.status_code == 200
    data = r.json()
    assert data["counts"]["total_matches"] == 1
    assert data["evidence"][0]["msg_id"] == "m2"
    assert "kedi bahçede" in data["answer"]

    r = client.get("/ask", params={"question": "kedi", "sender": "Ayşe",
                                   "max_evidence": 1})
    assert r.status_code == 200
    assert r.json()["evidence"][0]["sender_name"] == "Ayşe"

    r = client.get("/ask", params={"question": "   "})
    assert r.status_code == 400
    assert "question must not be empty" in r.json()["detail"]

    r = client.get("/ask")
    assert r.status_code == 400


def test_web_briefing_endpoint(client):
    r = client.get("/briefing", params={"period": "daily", "date": DAY})
    assert r.status_code == 200
    data = r.json()
    assert data["kind"] == "briefing" and data["messages"]["total"] == 3
    assert data["range"]["days"] == 1

    r = client.get("/briefing", params={"period": "weekly", "date": DAY})
    assert r.status_code == 200
    assert r.json()["range"]["days"] == 7

    r = client.get("/briefing", params={"period": "monthly"})
    assert r.status_code == 400
    assert "invalid briefing period" in r.json()["detail"]

    r = client.get("/briefing", params={"period": "daily", "date": "31/12/2026"})
    assert r.status_code == 400


def test_web_profile_endpoints(client):
    r = client.get("/profile/person", params={"query": "Ayşe"})
    assert r.status_code == 200
    data = r.json()
    assert data["kind"] == "person" and data["stats"]["messages"] == 1

    r = client.get("/profile/chat", params={"query": "Arkadaslar"})
    assert r.status_code == 200
    data = r.json()
    assert data["kind"] == "chat" and data["stats"]["participants"] == 2

    r = client.get("/profile/topic", params={"query": "sınav"})
    assert r.status_code == 200
    data = r.json()
    assert data["kind"] == "topic" and data["stats"]["total"] == 1

    for path in ("/profile/person", "/profile/chat", "/profile/topic"):
        r = client.get(path, params={"query": "   "})
        assert r.status_code == 400
    r = client.get("/profile/person", params={"query": "zeynep"})
    assert r.status_code == 400
    r = client.get("/profile/chat", params={"query": "olmayan xyz"})
    assert r.status_code == 400
    r = client.get("/profile/topic", params={"query": "sınav", "chat": "999"})
    assert r.status_code == 200
    assert r.json()["stats"]["total"] == 0


def test_web_new_routes_do_not_shadow_existing(client):
    assert client.get("/").status_code == 200
    r = client.get("/search", params={"q": "sınav"})
    assert r.status_code == 200 and r.json()["total"] == 1
    assert client.get("/chats").json()["chats"][0]["name"] == "Arkadaslar"
    assert client.get("/chat/1").status_code == 200
    assert client.get("/health").status_code == 200
