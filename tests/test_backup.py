from __future__ import annotations

import gzip
from datetime import UTC, datetime

import pytest

from wparchive.backup import maintain_backups


def _touch(backup_dir, stamp: str, data: bytes | None = None, gz: bool = False):
    suffix = ".sqlite.gz" if gz else ".sqlite"
    path = backup_dir / f"wparchive-{stamp}{suffix}"
    raw = data if data is not None else f"backup-{stamp}".encode()
    if gz:
        with gzip.open(path, "wb") as fh:
            fh.write(raw)
    else:
        path.write_bytes(raw)
    return path


def test_tiered_retention_keeps_newest_raw_gzips_older_and_prunes(tmp_path):
    now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    # newest raw
    newest = _touch(tmp_path, "20261228-143000")
    # same hour as newest -> not selected
    _touch(tmp_path, "20261228-141500")
    # two in the 12:xx hour -> neither selected (outside keep_last window)
    _touch(tmp_path, "20261228-125000")
    _touch(tmp_path, "20261228-121000")
    # daily/weekly selected
    day_prev = _touch(tmp_path, "20261227-200000")
    day_prev2 = _touch(tmp_path, "20261226-100000")
    week_prev = _touch(tmp_path, "20261220-100000")
    week_prev2 = _touch(tmp_path, "20261210-100000")
    # too old for 3-week window -> pruned
    _touch(tmp_path, "20261101-100000")
    # non-backup file is ignored
    keep_other = tmp_path / "notes.txt"
    keep_other.write_text("x")

    stats = maintain_backups(
        tmp_path, keep_last=2, keep_daily=5, keep_weekly=3, now=now
    )
    assert stats == {"kept": 5, "compressed": 4, "deleted": 4}

    names = sorted(p.name for p in tmp_path.iterdir())
    assert "notes.txt" in names
    assert "wparchive-20261228-143000.sqlite" in names
    assert "wparchive-20261228-143000.sqlite.gz" not in names
    for stamp in ("20261227-200000", "20261226-100000",
                  "20261220-100000", "20261210-100000"):
        assert f"wparchive-{stamp}.sqlite" not in names
        gz = tmp_path / f"wparchive-{stamp}.sqlite.gz"
        assert gz.exists()
        assert gz.stat().st_mode & 0o777 == 0o600
        with gzip.open(gz, "rb") as fh:
            assert fh.read() == f"backup-{stamp}".encode()

    for gone in ("20261228-141500", "20261228-125000",
                 "20261228-121000", "20261101-100000"):
        assert not (tmp_path / f"wparchive-{gone}.sqlite").exists()
        assert not (tmp_path / f"wparchive-{gone}.sqlite.gz").exists()
    assert newest.read_bytes() == b"backup-20261228-143000"


def test_existing_gz_selected_is_not_recompressed(tmp_path):
    now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    _touch(tmp_path, "20261228-140000")
    gz = _touch(tmp_path, "20261227-100000", b"old-data", gz=True)
    stats = maintain_backups(
        tmp_path, keep_last=24, keep_daily=14, keep_weekly=8, now=now
    )
    assert stats["kept"] == 2
    assert stats["compressed"] == 0
    assert gz.exists()
    with gzip.open(gz, "rb") as fh:
        assert fh.read() == b"old-data"


def test_stale_gz_twin_of_newest_is_removed(tmp_path):
    now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    _touch(tmp_path, "20261228-140000")
    stale = _touch(tmp_path, "20261228-140000", b"stale", gz=True)
    maintain_backups(tmp_path, now=now)
    assert not stale.exists()
    assert (tmp_path / "wparchive-20261228-140000.sqlite").exists()


def test_empty_backup_dir(tmp_path):
    assert maintain_backups(tmp_path) == {"kept": 0, "compressed": 0, "deleted": 0}


def test_invalid_retention_settings_refuse_to_prune(tmp_path):
    _touch(tmp_path, "20261228-140000")
    for kwargs in ({"keep_last": 0}, {"keep_daily": -1}, {"keep_weekly": 0}):
        with pytest.raises(ValueError):
            maintain_backups(tmp_path, **kwargs)
        assert (tmp_path / "wparchive-20261228-140000.sqlite").exists()
