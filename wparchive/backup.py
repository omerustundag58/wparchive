"""Tiered backup retention.

Policy (all times UTC, derived from the filename timestamp):
- always keep the newest backup as a plain .sqlite file;
- keep the newest backup per hour for the last ``keep_last`` hours;
- keep the newest backup per day for the last ``keep_daily`` days;
- keep the newest backup per ISO week for the last ``keep_weekly`` weeks;
- every other retained backup is compressed to .sqlite.gz (atomically,
  deterministic gzip header, mode 600) and the raw file is removed;
- backups that are not selected are deleted.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

log = logging.getLogger("wparchive.backup")

_NAME_RE = re.compile(r"^wparchive-(\d{8}-\d{6})\.sqlite(?:\.gz)?$")


def _parse(path: Path) -> datetime | None:
    m = _NAME_RE.match(path.name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _list_backups(backup_dir: Path) -> list[tuple[datetime, Path]]:
    """Unique backup stamps, preferring the plain .sqlite over .sqlite.gz."""
    by_stamp: dict[datetime, Path] = {}
    for path in backup_dir.iterdir():
        if not path.is_file():
            continue
        dt = _parse(path)
        if dt is None:
            continue
        current = by_stamp.get(dt)
        if current is None or (current.name.endswith(".gz") and path.name.endswith(".sqlite")):
            by_stamp[dt] = path
    return sorted(by_stamp.items())


def _newest_per(items: list[tuple[datetime, Path]], key) -> set[datetime]:
    groups: dict[object, tuple[datetime, Path]] = {}
    for dt, path in items:
        k = key(dt)
        if k not in groups or dt > groups[k][0]:
            groups[k] = (dt, path)
    return {dt for dt, _ in groups.values()}


def _compress(src: Path) -> Path:
    dest = src.with_name(src.name + ".gz")
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            with gzip.GzipFile(filename="", mode="wb", fileobj=fout,
                               mtime=0, compresslevel=9) as gz:
                while chunk := fin.read(1024 * 1024):
                    gz.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        tmp.chmod(0o600)
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def maintain_backups(
    backup_dir: str | Path,
    keep_last: int = 24,
    keep_daily: int = 14,
    keep_weekly: int = 8,
    now: datetime | None = None,
) -> dict:
    """Apply the tiered retention policy to *backup_dir* and return stats."""
    backup_dir = Path(backup_dir)
    for name, value in (
        ("keep_last", keep_last),
        ("keep_daily", keep_daily),
        ("keep_weekly", keep_weekly),
    ):
        if value < 1:
            raise ValueError(f"backup {name} must be >= 1 (got {value})")
    now = now or datetime.now(UTC)
    candidates = _list_backups(backup_dir)
    stats = {"kept": 0, "compressed": 0, "deleted": 0}
    if not candidates:
        return stats

    newest_dt = candidates[-1][0]
    selected: set[datetime] = {newest_dt}

    if keep_last > 0:
        cutoff = now - timedelta(hours=keep_last)
        recent = [(dt, p) for dt, p in candidates if dt >= cutoff]
        hourly = _newest_per(recent, lambda d: (d.date(), d.hour))
        selected |= set(sorted(hourly)[-keep_last:]) if hourly else set()

    if keep_daily > 0:
        cutoff = now - timedelta(days=keep_daily)
        daily = _newest_per(
            [(dt, p) for dt, p in candidates if dt >= cutoff],
            lambda d: d.date(),
        )
        selected |= daily

    if keep_weekly > 0:
        cutoff = now - timedelta(weeks=keep_weekly)
        weekly = _newest_per(
            [(dt, p) for dt, p in candidates if dt >= cutoff],
            lambda d: d.isocalendar()[:2],
        )
        selected |= weekly

    # Remove non-selected files first (including stale .gz counterparts).
    for dt, path in candidates:
        if dt in selected:
            continue
        base = path.name.removesuffix(".gz")
        for extra in (path.with_name(base), path.with_name(base + ".gz")):
            if extra.exists():
                extra.unlink(missing_ok=True)
        stats["deleted"] += 1

    # Compress every selected backup except the newest raw one.
    for dt, path in candidates:
        if dt not in selected:
            continue
        stats["kept"] += 1
        if dt == newest_dt and path.name.endswith(".sqlite"):
            # Drop a stale compressed twin of the newest raw backup.
            gz = path.with_name(path.name + ".gz")
            if gz.exists():
                gz.unlink(missing_ok=True)
            continue
        if path.name.endswith(".sqlite"):
            dest = _compress(path)
            path.unlink(missing_ok=True)
            stats["compressed"] += 1
            log.info("backup compressed %s -> %s", path.name, dest.name)

    return stats
