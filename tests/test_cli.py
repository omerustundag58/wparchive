from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta

from wparchive import normalize as nz
from wparchive.__main__ import main


def _conf(cfg) -> str:
    path = cfg.storage.root / "test-config.toml"
    path.write_text(f'[storage]\nroot = "{cfg.storage.root}"\n', encoding="utf-8")
    return str(path)


def _seed(store, **kw):
    base = {
        "msg_id": "c1",
        "chat_jid": "1203630001@g.us",
        "chat_name": "Test Grubu",
        "sender_jid": "15551234567@s.whatsapp.net",
        "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00",
        "kind": "text",
        "text": "kedi bahçede",
    }
    base.update(kw)
    return store.store_message(nz.normalize_message(base))


def test_cli_search_chats_messages_stats(cfg, store, capsys):
    _seed(store, msg_id="c1", text="kedi bahçede")
    _seed(store, msg_id="c2", text="gizli kedi notu")
    store.apply_deletion(nz.normalize_deletion(
        {"msg_id": "c2", "chat_jid": "1203630001@g.us"}))
    conf = _conf(cfg)

    assert main(["-c", conf, "search", "kedi", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 2 and data["count"] == 2
    assert all("raw_json" not in r for r in data["results"])

    assert main(["-c", conf, "search", "kedi", "--deleted", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 1 and data["results"][0]["msg_id"] == "c2"
    assert data["results"][0]["is_deleted"] == 1

    assert main(["-c", conf, "search", "kedi"]) == 0
    out = capsys.readouterr().out
    assert "2 result(s)" in out and "[SILINDI]" in out

    assert main(["-c", conf, "chats", "--json"]) == 0
    chats = json.loads(capsys.readouterr().out)
    assert chats["count"] == 1
    chat_id = chats["chats"][0]["id"]

    assert main(["-c", conf, "chats"]) == 0
    assert "Test Grubu" in capsys.readouterr().out

    assert main(["-c", conf, "messages", str(chat_id), "--json"]) == 0
    msgs = json.loads(capsys.readouterr().out)
    assert msgs["chat"]["id"] == chat_id and msgs["count"] == 2

    assert main(["-c", conf, "messages", str(chat_id)]) == 0
    assert "kedi bahçede" in capsys.readouterr().out

    assert main(["-c", conf, "messages", "999"]) == 1
    assert "not found" in capsys.readouterr().err

    assert main(["-c", conf, "stats", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["messages"] == 2
    assert stats["chats"] == 1
    assert stats["deleted_messages"] == 1
    assert stats["media"]["count"] == 0
    assert stats["earliest_message"] == "2026-12-14T10:00:00+00:00"

    assert main(["-c", conf, "stats"]) == 0
    out = capsys.readouterr().out
    assert "messages: 2" in out and "chats: 1" in out
    assert "deleted messages: 1" in out


def test_cli_export_all_includes_oldest_days(cfg, store, capsys):
    local_tz = datetime.now().astimezone().tzinfo
    today = datetime.now(UTC).astimezone().date()
    old_day = today - timedelta(days=3)
    old_ts = datetime.combine(old_day, time(12, 0), tzinfo=local_tz).astimezone(UTC).isoformat()
    today_ts = datetime.now(UTC).isoformat()
    _seed(store, msg_id="old", text="eski gun mesaji", sent_at=old_ts)
    _seed(store, msg_id="new", text="bugun mesaji", sent_at=today_ts)
    conf = _conf(cfg)

    assert main(["-c", conf, "export", "--all"]) == 0
    out = capsys.readouterr().out
    assert "exported 2 file(s)" in out
    slug_dir = cfg.storage.export_dir / "test-grubu"
    assert (slug_dir / f"{old_day.isoformat()}.md").is_file()
    assert (slug_dir / f"{today.isoformat()}.md").is_file()
    assert "eski gun mesaji" in (slug_dir / f"{old_day.isoformat()}.md").read_text(
        encoding="utf-8")


def test_cli_backup_writes_snapshot_and_retains(cfg, store, capsys):
    _seed(store, msg_id="b1", text="yedek")
    conf = _conf(cfg)
    assert main(["-c", conf, "backup"]) == 0
    out = capsys.readouterr().out
    assert "backup written:" in out and "kept=1" in out
    backups = list(cfg.storage.backup_dir.glob("wparchive-*.sqlite"))
    assert len(backups) == 1 and backups[0].stat().st_mode & 0o777 == 0o600


def test_cli_db_optimize_and_init(cfg, store, capsys):
    conf = _conf(cfg)
    assert main(["-c", conf, "init"]) == 0
    assert "storage ready" in capsys.readouterr().out
    assert main(["-c", conf, "db-optimize"]) == 0
    assert "database optimized" in capsys.readouterr().out


def test_cli_web_start_stop_status(cfg, store, capsys, monkeypatch):
    import subprocess
    import wparchive.__main__ as cli

    calls = []
    state = {"active": "inactive", "enabled": "disabled"}

    def fake(*args, timeout=30):
        calls.append(args)
        action = args[0]
        if action == "is-active":
            return subprocess.CompletedProcess([], 0 if state["active"] == "active" else 3,
                                               state["active"] + "\n", "")
        if action == "is-enabled":
            return subprocess.CompletedProcess([], 1, state["enabled"] + "\n", "")
        if action in {"start", "restart"}:
            state["active"] = "active"
        elif action == "stop":
            state["active"] = "inactive"
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(cli, "_systemctl_user", fake)
    conf = _conf(cfg)
    url = f"http://{cfg.web.host}:{cfg.web.port}"

    assert main(["-c", conf, "web", "status"]) == 1
    out = capsys.readouterr().out
    assert "inactive" in out and "autostart: disabled" in out

    assert main(["-c", conf, "web", "start"]) == 0
    assert url in capsys.readouterr().out
    assert ("start", "wparchive-web.service") in calls

    assert main(["-c", conf, "web", "status"]) == 0
    out = capsys.readouterr().out
    assert "active" in out and url in out

    assert main(["-c", conf, "web", "stop"]) == 0
    assert "stopped" in capsys.readouterr().out
    assert ("stop", "wparchive-web.service") in calls

    assert main(["-c", conf, "web", "restart"]) == 0
    assert "restarted" in capsys.readouterr().out
    assert ("restart", "wparchive-web.service") in calls


def test_cli_web_control_reports_systemd_error(cfg, store, capsys, monkeypatch):
    import subprocess
    import wparchive.__main__ as cli

    def fake(*args, timeout=30):
        return subprocess.CompletedProcess([], 5, "", "Failed to connect to bus\n")

    monkeypatch.setattr(cli, "_systemctl_user", fake)
    conf = _conf(cfg)
    assert main(["-c", conf, "web", "stop"]) == 1
    err = capsys.readouterr().err
    assert "web stop failed" in err and "Failed to connect to bus" in err


def test_cli_search_and_messages_type_filters(cfg, store, capsys):
    store.upsert_media({
        "sha256": "c" * 64, "path": "/tmp/c.ogg", "mime": "audio/ogg",
        "orig_size": 10, "stored_size": 8, "compressed": 1,
    })
    _seed(store, msg_id="ft1", kind="text", text="düz metin")
    _seed(store, msg_id="fa1", kind="audio", text=None)
    _seed(store, msg_id="fd1", kind="document", text=None)
    _seed(store, msg_id="fm1", kind="image", text="foto")
    store.set_media_sha256(1, "fa1", "c" * 64)
    conf = _conf(cfg)

    def search_ids(*extra):
        assert main(["-c", conf, "search", *extra, "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        return {r["msg_id"] for r in data["results"]}, data["total"]

    assert search_ids("--type", "text") == ({"ft1"}, 1)
    assert search_ids("--type", "audio") == ({"fa1"}, 1)
    assert search_ids("--type", "document") == ({"fd1"}, 1)
    assert search_ids("--type", "media") == ({"fm1"}, 1)
    assert search_ids("--with-media", "yes") == ({"fa1"}, 1)
    assert search_ids("--type", "text", "--with-media", "no") == ({"ft1"}, 1)

    assert main(["-c", conf, "messages", "1", "--type", "audio", "--json"]) == 0
    msgs = json.loads(capsys.readouterr().out)
    assert [m["msg_id"] for m in msgs["messages"]] == ["fa1"]

    assert main(["-c", conf, "search", "--type", "media", "--with-media", "yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
