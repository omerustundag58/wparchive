from __future__ import annotations

from wparchive.config import load_config


def test_backup_defaults_and_mcp_section(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text(
        '[storage]\nroot = "/tmp/example"\n'
        '[mcp]\nhost = "0.0.0.0"\nport = 9999\n',
        encoding="utf-8",
    )
    cfg = load_config(conf)
    assert cfg.storage.backup_keep_last == 24
    assert cfg.storage.backup_keep_daily == 14
    assert cfg.storage.backup_keep_weekly == 8
    assert cfg.mcp.host == "0.0.0.0"
    assert cfg.mcp.port == 9999
    assert cfg.session_db_name == "wparchive_neonize.db"
    assert cfg.disk_warn_pct == 90


def test_top_level_session_db_name_and_disk_warn_pct(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text(
        'session_db_name = "custom.db"\n'
        'disk_warn_pct = 80\n'
        '[storage]\nroot = "/tmp/example"\n'
        'backup_keep_last = 12\n'
        'backup_keep_daily = 7\n'
        'backup_keep_weekly = 4\n',
        encoding="utf-8",
    )
    cfg = load_config(conf)
    assert cfg.session_db_name == "custom.db"
    assert cfg.disk_warn_pct == 80
    assert cfg.storage.backup_keep_last == 12
    assert cfg.storage.backup_keep_daily == 7
    assert cfg.storage.backup_keep_weekly == 4


def test_legacy_nested_top_level_keys_fallback_and_warn(tmp_path, caplog):
    conf = tmp_path / "config.toml"
    conf.write_text(
        '[storage]\nroot = "/tmp/example"\n'
        '[chats]\n'
        'session_db_name = "legacy.db"\n'
        'disk_warn_pct = 75\n',
        encoding="utf-8",
    )
    with caplog.at_level("WARNING", logger="wparchive.config"):
        cfg = load_config(conf)
    assert cfg.session_db_name == "legacy.db"
    assert cfg.disk_warn_pct == 75
    assert "legacy" not in caplog.text  # never log values
    assert "session_db_name" in caplog.text
    assert "disk_warn_pct" in caplog.text
