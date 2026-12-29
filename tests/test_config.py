from __future__ import annotations

from wparchive.config import ensure_dirs, load_config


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


def test_semantic_config_section_and_defaults(tmp_path):
    conf = tmp_path / "config.toml"
    conf.write_text(
        '[storage]\nroot = "/tmp/example"\n'
        '[semantic]\nmodel = "custom-model"\ndimensions = 256\n'
        'min_score = 0.5\nport = 9998\nurl = "http://127.0.0.1:9999"\n',
        encoding="utf-8",
    )
    cfg = load_config(conf)
    assert cfg.semantic.model == "custom-model"
    assert cfg.semantic.dimensions == 256
    assert cfg.semantic.min_score == 0.5
    assert cfg.semantic.port == 9998
    assert cfg.semantic.url == "http://127.0.0.1:9999"
    # defaults when omitted
    conf2 = tmp_path / "config2.toml"
    conf2.write_text('[storage]\nroot = "/tmp/example"\n', encoding="utf-8")
    cfg2 = load_config(conf2)
    assert cfg2.semantic.enabled is True
    assert cfg2.semantic.model == "qwen3-embedding-0.6b"
    assert cfg2.semantic.dimensions == 512
    assert cfg2.semantic.min_score == 0.65


def test_timezone_config_default_file_and_env(tmp_path, monkeypatch):
    conf = tmp_path / "config.toml"
    conf.write_text(
        '[storage]\nroot = "/tmp/example"\n'
        'timezone = "Asia/Tokyo"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("WPARCHIVE_TIMEZONE", raising=False)
    assert load_config(conf).timezone == "Asia/Tokyo"

    # env wins over the file value
    monkeypatch.setenv("WPARCHIVE_TIMEZONE", "Europe/Berlin")
    assert load_config(conf).timezone == "Europe/Berlin"

    monkeypatch.delenv("WPARCHIVE_TIMEZONE", raising=False)
    cfg2 = load_config(tmp_path / "missing.toml")
    assert cfg2.timezone == "Europe/Istanbul"


def test_ensure_dirs_creates_semantic_dir(cfg):
    assert cfg.storage.semantic_dir.is_dir()
    assert (cfg.storage.semantic_dir.stat().st_mode & 0o777) == 0o700


def test_api_token_config_and_env_override(tmp_path, monkeypatch):
    conf = tmp_path / "config.toml"
    conf.write_text(
        '[storage]\nroot = "/tmp/example"\n'
        '[api]\ntoken = "from-file"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("WPARCHIVE_API_TOKEN", raising=False)
    assert load_config(conf).api.token == "from-file"

    # env wins over the file value and strips surrounding whitespace
    monkeypatch.setenv("WPARCHIVE_API_TOKEN", "  from-env  ")
    assert load_config(conf).api.token == "from-env"

    conf2 = tmp_path / "config2.toml"
    conf2.write_text('[storage]\nroot = "/tmp/example"\n', encoding="utf-8")
    monkeypatch.delenv("WPARCHIVE_API_TOKEN", raising=False)
    assert load_config(conf2).api.token == ""
