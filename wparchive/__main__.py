"""Entry point: python -m wparchive {run|web|export|backup|init|sync-names|db-optimize}

Log policy: message content and full phone numbers are NEVER written to the
logs (journald) — jids are masked, media is referenced by sha256/kind only.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Config, ensure_dirs, load_config
from .normalize import mask_jid

os.umask(0o077)  # files 600, dirs 700

_FULL_JID_RE = re.compile(r"\b(\d{2})\d{3,}(\d{2})@([A-Za-z0-9.]+)\b")


class RedactFilter(logging.Filter):
    """Defence-in-depth: mask any full phone-number jid in third-party logs."""

    @staticmethod
    def _mask(text: str) -> str:
        return _FULL_JID_RE.sub(lambda m: f"{m.group(1)}****{m.group(2)}@{m.group(3)}", text)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = self._mask(record.msg)
            if record.args:
                record.args = tuple(
                    self._mask(a) if isinstance(a, str) else a for a in record.args
                )
        except Exception:  # noqa: BLE001
            pass
        return True


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    for h in logging.getLogger().handlers:
        h.addFilter(RedactFilter())
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _open_store(cfg: Config):
    from .store import Store

    return Store(cfg.storage.db_path)


def cmd_init(cfg: Config) -> int:
    ensure_dirs(cfg)
    _open_store(cfg).close()
    print(f"storage ready at {cfg.storage.root}")
    return 0


def cmd_run(cfg: Config, show_qr: bool) -> int:
    from .client import ArchiveClient

    ensure_dirs(cfg)
    store = _open_store(cfg)
    client = ArchiveClient(cfg, store, show_qr=show_qr)
    try:
        client.run()
    finally:
        store.close()
    return 0


def cmd_web(cfg: Config) -> int:
    from .web import run_web

    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        run_web(cfg, store)
    finally:
        store.close()
    return 0


def cmd_export(cfg: Config, days: int, date_str: str | None, all_days: bool) -> int:
    from .export import export_day, export_recent

    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        if date_str:
            day = datetime.fromisoformat(date_str).date()
            files = export_day(store, cfg, day)
        elif all_days:
            files = []
            first = store.search(page=1, page_size=1)
            if first:
                first_date = datetime.fromisoformat(first[0]["sent_at"]).date()
                today = datetime.now(UTC).astimezone().date()
                day = first_date
                while day <= today:
                    files.extend(export_day(store, cfg, day))
                    day += timedelta(days=1)
        else:
            files = export_recent(store, cfg, days=days)
        print(f"exported {len(files)} file(s)")
        for f in files[:10]:
            print(f"  {f}")
        return 0
    finally:
        store.close()


def cmd_sync_names(cfg: Config) -> int:
    from .namesync import sync_names

    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        stats = sync_names(store, cfg.session_db_path)
        print("name sync:", ", ".join(f"{k}={v}" for k, v in stats.items()))
        return 0
    finally:
        store.close()


def cmd_backup(cfg: Config) -> int:
    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        from .store import disk_usage_pct

        logging.getLogger("wparchive").info(
            "backup start: disk %.1f%% used, %d messages",
            disk_usage_pct(cfg.storage.root), store.count_messages(),
        )
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        dest = cfg.storage.backup_dir / f"wparchive-{stamp}.sqlite"
        store.backup_to(dest)
        dest.chmod(0o600)
        # retention: keep the newest N backups (N = keep_backups_days)
        backups = sorted(
            p for p in cfg.storage.backup_dir.glob("wparchive-*.sqlite") if p.is_file()
        )
        for old in backups[: max(0, len(backups) - cfg.storage.keep_backups_days)]:
            old.unlink(missing_ok=True)
        print(f"backup written: {dest} ({len(backups)} total, "
              f"keeping {cfg.storage.keep_backups_days})")
        return 0
    finally:
        store.close()


def cmd_db_optimize(cfg: Config) -> int:
    """One-off maintenance: FTS5 'optimize' merge + WAL checkpoint.
    Explicit command only — never runs automatically."""
    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        store.optimize_db()
        print("database optimized: FTS index merged, WAL checkpointed")
        return 0
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wparchive", description="read-only WhatsApp archive")
    parser.add_argument("-c", "--config", default=None, help="path to config.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="run the archiver (connects to WhatsApp)")
    p_run.add_argument("--show-qr", action="store_true", help="print QR to terminal too")

    sub.add_parser("web", help="run the search web UI")
    sub.add_parser("init", help="create storage directories and database schema")

    p_exp = sub.add_parser("export", help="generate Markdown dumps")
    p_exp.add_argument("--days", type=int, default=2, help="last N days (default 2)")
    p_exp.add_argument("--date", default=None, help="export a single day (YYYY-MM-DD)")
    p_exp.add_argument("--all", action="store_true", dest="all_days", help="export all days")

    sub.add_parser("backup", help="snapshot the SQLite database to backup/")
    sub.add_parser("sync-names", help="backfill contact/chat/sender names from the WhatsApp session store")
    sub.add_parser("db-optimize", help="one-off maintenance: merge FTS index b-trees, checkpoint WAL")

    args = parser.parse_args(argv)
    _setup_logging()
    cfg = load_config(args.config)
    if args.cmd == "run":
        return cmd_run(cfg, show_qr=args.show_qr)
    if args.cmd == "web":
        return cmd_web(cfg)
    if args.cmd == "init":
        return cmd_init(cfg)
    if args.cmd == "export":
        return cmd_export(cfg, days=args.days, date_str=args.date, all_days=args.all_days)
    if args.cmd == "backup":
        return cmd_backup(cfg)
    if args.cmd == "sync-names":
        return cmd_sync_names(cfg)
    if args.cmd == "db-optimize":
        return cmd_db_optimize(cfg)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
