from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wparchive import normalize as nz
from wparchive.__main__ import main
from wparchive.doctor import render_text, run_doctor

# Fixed clock for direct run_doctor() calls (backup stamps are derived from
# it); CLI tests stamp backups relative to the real clock instead because
# main() does not accept an injected now.
NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _semantic_disabled_by_default(cfg):
    # Existing health tests focus on the core archive; semantic checks have
    # dedicated tests below that enable the feature and build an index.
    cfg.semantic.enabled = False


def _conf(cfg) -> str:
    path = cfg.storage.root / "test-config.toml"
    path.write_text(f'[storage]\nroot = "{cfg.storage.root}"\n', encoding="utf-8")
    return str(path)


def _seed(store, **kw):
    base = {
        "msg_id": "m1",
        "chat_jid": "1203630001@g.us",
        "chat_name": "Test Grubu",
        "sender_jid": "15551234567@s.whatsapp.net",
        "sender_name": "Ali",
        "sent_at": "2026-12-14T10:00:00+00:00",
        "kind": "text",
        "text": "merhaba dünya",
    }
    base.update(kw)
    return store.store_message(nz.normalize_message(base))


def _media_file(cfg, sha: str) -> Path:
    d = cfg.storage.media_dir / "ab"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sha}.webp"
    p.write_bytes(b"fake image " + sha[:8].encode())
    return p


def _add_media_row(store, cfg, sha: str, path: str | None = None) -> None:
    store.upsert_media({
        "sha256": sha,
        "path": path or str(cfg.storage.media_dir / "ab" / f"{sha}.webp"),
        "mime": "image/webp",
        "orig_size": 100,
        "stored_size": 50,
        "compressed": 1,
    })


def _backup_file(cfg, dt: datetime, gz: bool = False) -> Path:
    stamp = dt.strftime("%Y%m%d-%H%M%S")
    name = f"wparchive-{stamp}.sqlite" + (".gz" if gz else "")
    path = cfg.storage.backup_dir / name
    if gz:
        import gzip

        with gzip.open(path, "wb") as fh:
            fh.write(b"backup")
    else:
        path.write_bytes(b"backup")
    return path


def _session(cfg) -> None:
    cfg.session_db_path.write_bytes(b"neonize-session")


def _patch_disk(monkeypatch) -> None:
    # Keep the disk-usage check off the test machine's real disk state.
    monkeypatch.setattr("wparchive.doctor.disk_usage_pct", lambda p: 40.0)


def _issue_pairs(report) -> set[tuple[str, str]]:
    return {(i["check"], i["status"]) for i in report["issues"]}


def _tree(root: Path) -> list[str]:
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()
    )


# ------------------------------------------------------------------ healthy
def test_clean_archive_is_healthy(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    sha = "a" * 64
    _media_file(cfg, sha)
    _add_media_row(store, cfg, sha)
    _seed(store)
    _backup_file(cfg, NOW - timedelta(hours=2))
    _session(cfg)

    report = run_doctor(cfg, now=NOW)

    assert report["healthy"] is True
    assert report["critical"] == 0
    assert report["warnings"] == 0
    assert report["issues"] == []
    assert report["checked_at"] == NOW.isoformat()
    assert report["counts"] == {"messages": 1, "chats": 1, "media": 1, "events": 0}
    assert report["database"]["exists"] is True
    assert report["database"]["quick_check"] == "ok"
    assert report["database"]["foreign_key_violations"] == 0
    assert report["fts"] == {
        "present": True, "messages": 1, "indexed": 1,
        "missing_in_index": 0, "stale_in_index": 0, "consistent": True,
    }
    assert report["media_files"] == {"registered": 1, "missing": 0, "missing_samples": []}
    assert report["orphan_media"]["count"] == 0
    assert report["disk"]["used_percent"] == 40.0
    assert report["backups"]["count"] == 1
    assert report["backups"]["age_hours"] == pytest.approx(2.0, abs=0.01)
    assert report["session_db"]["exists"] is True


def test_missing_session_db_is_warning_only(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, NOW - timedelta(hours=1))

    report = run_doctor(cfg, now=NOW)

    assert report["healthy"] is True
    assert report["critical"] == 0
    assert report["session_db"]["exists"] is False
    assert _issue_pairs(report) == {("session", "warning")}


# -------------------------------------------------------------------- media
def test_missing_media_file_detected(cfg, store):
    sha = "b" * 64
    _add_media_row(store, cfg, sha)  # file never created on disk

    report = run_doctor(cfg, now=NOW)

    assert report["healthy"] is False
    assert report["media_files"]["registered"] == 1
    assert report["media_files"]["missing"] == 1
    assert report["media_files"]["missing_samples"] == [sha]
    assert ("media", "critical") in _issue_pairs(report)


def test_legacy_media_path_resolved_to_current_root(cfg, store):
    sha = "c" * 64
    _media_file(cfg, sha)  # lives under the configured root...
    _add_media_row(store, cfg, sha, path=f"/mnt/wparsiv/media/ab/{sha}.webp")  # ...DB says legacy

    report = run_doctor(cfg, now=NOW)

    assert report["media_files"]["missing"] == 0
    assert report["orphan_media"]["count"] == 0  # resolved path counts as referenced


def test_orphan_media_detected_and_temp_files_ignored(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    sha = "d" * 64
    _media_file(cfg, sha)
    _add_media_row(store, cfg, sha)
    _backup_file(cfg, NOW - timedelta(hours=1))
    _session(cfg)
    orphan = cfg.storage.media_dir / "xx" / ("e" * 64 + ".jpg")
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"stray")
    (cfg.storage.media_dir / "download.part").write_bytes(b"partial")
    (cfg.storage.media_dir / ".hidden.tmp").write_bytes(b"temp")

    report = run_doctor(cfg, now=NOW)

    assert report["healthy"] is True  # orphan files are a warning, not critical
    assert report["critical"] == 0
    assert report["orphan_media"]["count"] == 1
    assert report["orphan_media"]["samples"] == [orphan.name]
    assert report["orphan_media"]["total_bytes"] == len(b"stray")
    assert _issue_pairs(report) == {("orphan_media", "warning")}


# ------------------------------------------------------------------ backups
def test_no_backup_is_critical(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)

    report = run_doctor(cfg, now=NOW)

    assert report["healthy"] is False
    assert report["backups"]["count"] == 0
    assert ("backups", "critical") in _issue_pairs(report)


def test_backup_age_warning_and_critical_tiers(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)
    _session(cfg)

    stale = _backup_file(cfg, NOW - timedelta(hours=30), gz=True)  # .sqlite.gz supported
    report = run_doctor(cfg, now=NOW)
    assert report["healthy"] is True and report["critical"] == 0
    assert report["backups"]["count"] == 1
    assert report["backups"]["age_hours"] == pytest.approx(30.0, abs=0.01)
    assert _issue_pairs(report) == {("backups", "warning")}

    stale.unlink()
    _backup_file(cfg, NOW - timedelta(hours=80))
    report = run_doctor(cfg, now=NOW)
    assert report["healthy"] is False
    assert report["backups"]["count"] == 1
    assert report["backups"]["age_hours"] == pytest.approx(80.0, abs=0.01)
    assert _issue_pairs(report) == {("backups", "critical")}


# --------------------------------------------------------------- database
def test_missing_database_handled(cfg, monkeypatch):
    _patch_disk(monkeypatch)
    _backup_file(cfg, NOW - timedelta(hours=1))
    _session(cfg)

    report = run_doctor(cfg, now=NOW)

    assert report["database"]["exists"] is False
    assert report["healthy"] is False
    assert report["critical"] == 1 and report["warnings"] == 0
    assert report["counts"] == {"messages": None, "chats": None, "media": None, "events": None}
    assert report["fts"]["present"] is None
    assert report["media_files"]["registered"] is None
    assert render_text(report)  # renders without crashing


def test_garbage_database_handled(cfg, monkeypatch):
    _patch_disk(monkeypatch)
    _backup_file(cfg, datetime.now(UTC) - timedelta(hours=1))
    _session(cfg)
    cfg.storage.db_path.write_bytes(b"this is not a sqlite database" * 32)

    report = run_doctor(cfg)

    assert report["database"]["exists"] is True
    assert report["database"]["error"] is not None
    assert report["healthy"] is False
    assert report["critical"] == 1 and report["warnings"] == 0
    assert "UNHEALTHY" in render_text(report)


def test_corrupt_database_detected(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)
    store.close()
    db = cfg.storage.db_path
    data = bytearray(db.read_bytes())
    assert len(data) > 8192  # page 2 (offsets 4096..8191) exists
    data[4096:4600] = b"\x00" * 504  # smash page 2's header + content
    db.write_bytes(bytes(data))

    report = run_doctor(cfg, now=NOW)

    assert report["database"]["exists"] is True
    assert report["healthy"] is False and report["critical"] >= 1
    assert (
        report["database"]["quick_check"] != "ok"
        or report["database"]["error"]
        or report["counts"]["messages"] is None
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_unreadable_database_handled(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, datetime.now(UTC) - timedelta(hours=1))
    _session(cfg)
    store.close()
    db = cfg.storage.db_path
    db.chmod(0o000)
    try:
        report = run_doctor(cfg)
    finally:
        db.chmod(0o644)

    assert report["healthy"] is False
    assert report["critical"] == 1 and report["warnings"] == 0
    assert "cannot open" in report["database"]["error"]


# --------------------------------------------------------------------- fts
def test_fts_missing_row_detected(cfg, store):
    _seed(store, msg_id="f1", text="bir")
    _seed(store, msg_id="f2", text="iki")
    store.close()
    raw = sqlite3.connect(cfg.storage.db_path)
    try:  # bypass the Store: write a row without the FTS insert trigger
        raw.execute("DROP TRIGGER IF EXISTS messages_fts_insert")
        raw.execute(
            "INSERT INTO messages(chat_id, msg_id, sent_at, received_at, kind)"
            " VALUES(1, 'f3', '2026-12-14T11:00:00+00:00',"
            " '2026-12-14T11:00:00+00:00', 'text')"
        )
        raw.commit()
    finally:
        raw.close()

    report = run_doctor(cfg, now=NOW)

    assert report["fts"]["messages"] == 3
    assert report["fts"]["indexed"] == 2
    assert report["fts"]["missing_in_index"] == 1
    assert report["fts"]["stale_in_index"] == 0
    assert report["fts"]["consistent"] is False
    assert report["healthy"] is False
    assert ("fts", "critical") in _issue_pairs(report)


def test_fts_stale_index_row_detected(cfg, store):
    _seed(store, msg_id="f1", text="bir")
    store.close()
    raw = sqlite3.connect(cfg.storage.db_path)
    try:  # delete without the FTS delete trigger -> index keeps a ghost row
        raw.execute("DROP TRIGGER IF EXISTS messages_fts_delete")
        raw.execute("DELETE FROM messages")
        raw.commit()
    finally:
        raw.close()

    report = run_doctor(cfg, now=NOW)

    assert report["fts"]["messages"] == 0
    assert report["fts"]["indexed"] == 1
    assert report["fts"]["stale_in_index"] == 1
    assert report["fts"]["consistent"] is False
    assert report["healthy"] is False


def test_fts_table_missing_detected(cfg, store):
    _seed(store, msg_id="f1", text="bir")
    store.close()
    raw = sqlite3.connect(cfg.storage.db_path)
    try:
        raw.execute("DROP TABLE messages_fts")
        raw.commit()
    finally:
        raw.close()

    report = run_doctor(cfg, now=NOW)

    assert report["fts"]["present"] is False
    assert report["healthy"] is False
    assert ("fts", "critical") in _issue_pairs(report)


# --------------------------------------------------------------------- CLI
def test_cli_doctor_json_and_human_output(cfg, store, capsys, monkeypatch):
    _patch_disk(monkeypatch)
    sha = "e" * 64
    _media_file(cfg, sha)
    _add_media_row(store, cfg, sha)
    _seed(store)
    _backup_file(cfg, datetime.now(UTC) - timedelta(hours=1))
    _session(cfg)
    conf = _conf(cfg)

    assert main(["-c", conf, "doctor", "--json"]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)  # stdout is exactly one JSON document
    assert captured.err == ""
    assert data["healthy"] is True and data["critical"] == 0
    assert data["counts"]["messages"] == 1
    assert data["database"]["exists"] is True
    assert data["fts"]["consistent"] is True

    assert main(["-c", conf, "doctor"]) == 0
    human = capsys.readouterr()
    assert "wparchive doctor" in human.out
    assert "database :" in human.out and "result   : HEALTHY" in human.out
    with pytest.raises(json.JSONDecodeError):
        json.loads(human.out)


def test_cli_doctor_exit_codes_and_issue_lines(cfg, capsys, monkeypatch):
    _patch_disk(monkeypatch)
    conf = _conf(cfg)  # no database at all

    assert main(["-c", conf, "doctor", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["healthy"] is False and data["critical"] >= 1
    assert any(i["check"] == "database" and i["status"] == "critical"
               for i in data["issues"])

    assert main(["-c", conf, "doctor"]) == 1
    human = capsys.readouterr()
    assert "UNHEALTHY" in human.out and "[critical] database:" in human.out


# -------------------------------------------------------------- read-only
def test_doctor_never_writes_or_creates_files(cfg, store, capsys, monkeypatch):
    _patch_disk(monkeypatch)
    sha = "f" * 64
    _media_file(cfg, sha)
    _add_media_row(store, cfg, sha)
    _seed(store)
    _backup_file(cfg, datetime.now(UTC) - timedelta(hours=1))
    _session(cfg)
    conf = _conf(cfg)

    db = cfg.storage.db_path
    before_bytes = db.read_bytes()
    before_mtime = db.stat().st_mtime_ns
    before_tree = _tree(cfg.storage.root)

    assert main(["-c", conf, "doctor", "--json"]) == 0
    capsys.readouterr()

    assert db.read_bytes() == before_bytes
    assert db.stat().st_mtime_ns == before_mtime
    assert _tree(cfg.storage.root) == before_tree  # nothing created/removed


def test_doctor_closed_archive_creates_no_sidecar_files(cfg, store, capsys, monkeypatch):
    """Regression: mode=ro on a clean WAL-mode DB used to create -shm/-wal."""
    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, datetime.now(UTC) - timedelta(hours=1))
    _session(cfg)
    conf = _conf(cfg)
    store.close()
    db = cfg.storage.db_path
    assert not Path(str(db) + "-wal").exists()
    assert not Path(str(db) + "-shm").exists()
    before_tree = _tree(cfg.storage.root)

    assert main(["-c", conf, "doctor", "--json"]) == 0
    capsys.readouterr()

    assert _tree(cfg.storage.root) == before_tree
    assert not Path(str(db) + "-wal").exists()
    assert not Path(str(db) + "-shm").exists()


def test_doctor_leaves_hot_wal_untouched(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)
    wal = Path(str(cfg.storage.db_path) + "-wal")
    assert wal.exists() and wal.stat().st_size > 0
    wal_before = wal.read_bytes()

    report = run_doctor(cfg)

    assert report["counts"]["messages"] == 1  # reads through the live WAL
    assert wal.read_bytes() == wal_before     # no checkpoint, no WAL write


def test_render_text_reports_fts_unavailable_when_consistent_unknown(
    cfg, store, monkeypatch,
):
    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, NOW - timedelta(hours=1))
    _session(cfg)
    report = run_doctor(cfg, now=NOW)
    assert report["fts"]["present"] is True
    report["fts"]["consistent"] = None

    text = render_text(report)

    assert "fts      : unavailable" in text
    assert "OUT OF SYNC" not in text


def test_doctor_opens_readonly_file(cfg, store, monkeypatch):
    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, datetime.now(UTC) - timedelta(hours=1))
    _session(cfg)
    store.close()
    db = cfg.storage.db_path
    db.chmod(0o444)
    before = db.read_bytes()
    try:
        report = run_doctor(cfg)
        assert report["healthy"] is True
        assert report["counts"]["messages"] == 1
    finally:
        db.chmod(0o644)
    assert db.read_bytes() == before


# ---------------------------------------------------------------- semantic
class _DoctorFakeEngine:
    def embed_texts(self, texts, *, query=False):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    def close(self):
        pass


def test_doctor_semantic_index_checks(cfg, store, monkeypatch):
    from wparchive.semantic import build_index

    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, NOW - timedelta(hours=1))
    _session(cfg)
    cfg.semantic.enabled = True
    cfg.semantic.model = "doctor-fake-model"
    cfg.semantic.dimensions = 4
    cfg.semantic.min_score = 0.0

    # Enabled but no index yet -> warning, not critical
    report = run_doctor(cfg, now=NOW)
    assert report["healthy"] is True and report["critical"] == 0
    assert report["semantic"]["enabled"] is True
    assert report["semantic"]["built"] is False
    assert ("semantic", "warning") in _issue_pairs(report)
    assert "semantic : not built" in render_text(report)

    build_index(store, cfg, engine=_DoctorFakeEngine())
    report = run_doctor(cfg, now=NOW)
    assert ("semantic", "warning") not in _issue_pairs(report)
    assert report["semantic"]["built"] is True
    assert report["semantic"]["eligible_messages"] == 1
    assert report["semantic"]["indexed_messages"] == 1
    assert "semantic : ok" in render_text(report)

    # Changing pooling makes the index stale and surfaces a warning
    cfg.semantic.pooling = "mean"
    report = run_doctor(cfg, now=NOW)
    assert report["healthy"] is True
    assert report["semantic"]["stale_config"] is True
    assert ("semantic", "warning") in _issue_pairs(report)
    assert "semantic : STALE CONFIG" in render_text(report)

    # Disabled feature is informational only
    cfg.semantic.enabled = False
    report = run_doctor(cfg, now=NOW)
    assert ("semantic", "warning") not in _issue_pairs(report)
    assert report["semantic"]["enabled"] is False
    assert "semantic : disabled" in render_text(report)


def test_doctor_semantic_lag_warning(cfg, store, monkeypatch):
    from wparchive import normalize as nz
    from wparchive.semantic import build_index

    _patch_disk(monkeypatch)
    _seed(store)
    _backup_file(cfg, NOW - timedelta(hours=1))
    _session(cfg)
    cfg.semantic.enabled = True
    cfg.semantic.model = "doctor-lag-model"
    cfg.semantic.dimensions = 4
    cfg.semantic.min_score = 0.0
    build_index(store, cfg, engine=_DoctorFakeEngine())
    for i in range(60):
        store.store_message(nz.normalize_message({
            "msg_id": f"lag-{i}", "chat_jid": "1203630001@g.us",
            "chat_name": "Test Grubu",
            "sender_jid": "15551234567@s.whatsapp.net", "sender_name": "Ali",
            "sent_at": "2026-12-14T11:00:00+00:00", "kind": "text",
            "text": f"yeni mesaj {i}",
        }))
    report = run_doctor(cfg, now=NOW)
    assert report["semantic"]["eligible_messages"] == 61
    assert report["semantic"]["indexed_messages"] == 1
    assert any(i["check"] == "semantic" and "lags archive" in i["message"]
               for i in report["issues"])
