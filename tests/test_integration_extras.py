from __future__ import annotations

import asyncio
import json
from pathlib import Path

from wparchive import normalize as nz
from wparchive.__main__ import main
from wparchive.config import ensure_dirs
from wparchive.extract import ExtractConfig, extraction_status, run_extraction
from wparchive.mcp_server import create_mcp_server
from wparchive.service import ArchiveService
from wparchive.store import Store
from wparchive.tasks import add_task, extract_tasks


def test_config_extras_and_dirs(tmp_path):
    from wparchive.config import load_config
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[storage]\nroot = "%s"\n[extract]\nocr_langs = "eng"\n[tasks]\nmin_confidence = 0.5\n' % (tmp_path / "root"))
    cfg = load_config(cfg_file)
    assert cfg.storage.extract_db_path == tmp_path / "root/extract/text.sqlite"
    assert cfg.storage.tasks_db_path == tmp_path / "root/tasks/tasks.sqlite"
    assert cfg.extract.ocr_langs == "eng"
    assert cfg.extract.whisper_model.endswith("ggml-base-q5_1.bin")
    assert cfg.tasks.min_confidence == 0.5
    assert cfg.tasks.timezone == "Europe/Istanbul"
    ensure_dirs(cfg)
    assert cfg.storage.extract_dir.is_dir() and cfg.storage.tasks_dir.is_dir()


def test_media_text_search_and_mcp_status(tmp_path):
    binary = tmp_path / "fake-tess"
    binary.write_text("#!/bin/sh\necho 'kedi balik metni'\n")
    binary.chmod(0o755)
    root = tmp_path / "root"
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[storage]\nroot = "%s"\n[semantic]\nenabled = false\n[extract]\ntesseract = "%s"\nocr_langs = "eng"\n' % (root, binary))
    from wparchive.config import load_config
    cfg = load_config(cfg_file)
    ensure_dirs(cfg)
    store = Store(cfg.storage.db_path)
    img = cfg.storage.media_dir / "ab" / ("a" * 64 + ".webp")
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"fake-image")
    sha = "a" * 64
    store.upsert_media({"sha256": sha, "path": str(img), "mime": "image/webp", "orig_size": 10, "stored_size": 10, "compressed": 0})
    store.store_message(nz.normalize_message({"msg_id": "m1", "chat_jid": "1@g.us", "sender_jid": "2@s.whatsapp.net", "sent_at": "2026-12-29T10:00:00+00:00", "kind": "image", "caption": "foto"}))
    store.set_media_sha256(1, "m1", sha)
    stats = run_extraction(main_db_path=cfg.storage.db_path, storage=cfg.storage, extract_db_path=cfg.storage.extract_db_path, config=cfg.extract)
    assert stats["ok"] == 1
    svc = ArchiveService(store, cfg)
    data = svc.search_media_text("KEDİ")
    assert data["total"] == 1 and data["results"][0]["messages"][0]["msg_id"] == "m1"
    assert extraction_status(cfg.storage.extract_db_path)["ok"] == 1
    server = create_mcp_server(store, cfg)
    res = asyncio.run(server.call_tool("wparchive_search_media_text", {"q": "kedi"}))
    assert not res.is_error and res.structured_content["total"] == 1
    status = asyncio.run(server.call_tool("wparchive_extraction_status", {}))
    assert status.structured_content["ok"] == 1
    store.close()


def test_tasks_extract_service_cli_and_mcp(tmp_path, monkeypatch, capsys):
    root = tmp_path / "root"
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[storage]\nroot = "%s"\n[semantic]\nenabled = false\n' % root)
    from wparchive.config import load_config
    cfg = load_config(cfg_file)
    ensure_dirs(cfg)
    store = Store(cfg.storage.db_path)
    store.store_message(nz.normalize_message({"msg_id": "t1", "chat_jid": "1@g.us", "sender_jid": "2@s.whatsapp.net", "sent_at": "2026-12-29T10:00:00+00:00", "kind": "text", "text": "yarın 14:00 sınav unutma"}))
    store.close()
    stats = extract_tasks(main_db_path=cfg.storage.db_path, tasks_db_path=cfg.storage.tasks_db_path, config=cfg.tasks)
    assert stats["inserted"] == 1
    add_task(cfg.storage.tasks_db_path, "manuel görev", due_date="2026-12-30")
    store = Store(cfg.storage.db_path)
    svc = ArchiveService(store, cfg)
    listed = svc.list_tasks()
    assert listed["built"] and listed["count"] == 2
    assert svc.upcoming_tasks(days=30)["count"] >= 1
    assert svc.task_stats()["pending"] == 2
    server = create_mcp_server(store, cfg)
    res = asyncio.run(server.call_tool("wparchive_list_tasks", {}))
    assert not res.is_error and res.structured_content["count"] == 2
    up = asyncio.run(server.call_tool("wparchive_upcoming_tasks", {"days": 30, "include_undated": True}))
    assert not up.is_error and up.structured_content["count"] >= 1
    store.close()
    # CLI: list JSON + mark done (sidecar write only)
    rc = main(["-c", str(cfg_file), "tasks", "list", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 2
    tid = out["tasks"][0]["id"]
    assert main(["-c", str(cfg_file), "tasks", "done", str(tid)]) == 0
    capsys.readouterr()
    assert main(["-c", str(cfg_file), "tasks", "stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["done"] == 1


def test_cli_extract_search_media(tmp_path, capsys):
    binary = tmp_path / "fake-tess"
    binary.write_text("#!/bin/sh\necho 'belge icerigi'\n")
    binary.chmod(0o755)
    root = tmp_path / "root"
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[storage]\nroot = "%s"\n[semantic]\nenabled = false\n[extract]\ntesseract = "%s"\nocr_langs = "eng"\n' % (root, binary))
    from wparchive.config import load_config
    cfg = load_config(cfg_file)
    ensure_dirs(cfg)
    store = Store(cfg.storage.db_path)
    img = cfg.storage.media_dir / "cd" / ("c" * 64 + ".webp")
    img.parent.mkdir(parents=True, exist_ok=True)
    img.write_bytes(b"fake-image")
    store.upsert_media({"sha256": "c" * 64, "path": str(img), "mime": "image/webp", "orig_size": 10, "stored_size": 10, "compressed": 0})
    store.store_message(nz.normalize_message({"msg_id": "m9", "chat_jid": "1@g.us", "sender_jid": "2@s.whatsapp.net", "sent_at": "2026-12-29T10:00:00+00:00", "kind": "image", "caption": "x"}))
    store.set_media_sha256(1, "m9", "c" * 64)
    store.close()
    assert main(["-c", str(cfg_file), "extract", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["ok"] == 1
    assert main(["-c", str(cfg_file), "search-media", "belge", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 1 and data["results"][0]["messages"][0]["msg_id"] == "m9"
