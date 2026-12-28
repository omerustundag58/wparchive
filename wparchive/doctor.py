"""Read-only health/diagnostics checks for an archive storage root.

``wparchive doctor`` (wired up in __main__.py) runs the checks in this module
and prints a human-readable report, or JSON with --json. The command is
STRICTLY READ-ONLY:

- SQLite checks run on a temporary snapshot outside the storage root, opened
  read-only (``mode=ro`` + ``query_only=ON``) — never through Store, which
  creates the schema and switches WAL on. A clean database file is copied; a
  live WAL database is snapshotted with SQLite's backup API (or copied with
  its WAL if the shared-memory file is absent), so SQLite never creates
  ``-shm``/``-wal`` sidecar files under the storage root;
- only read-only statements run on the snapshot (PRAGMA quick_check /
  foreign_key_check and plain SELECTs) — no checkpoint, no FTS
  'optimize'/'rebuild' (those are INSERTs), no migrations;
- no file is created, modified, or removed anywhere under the storage root.

Status model (every check appends issues; ``healthy`` = no critical issues,
exit code 0/1 follows it):

critical (exit code 1)
  - database missing, unreadable, not a SQLite file, quick_check != 'ok',
    or foreign_key_check reports violations
  - a core table (messages/chats/media/events) is missing
  - messages_fts missing, unreadable, or inconsistent with messages
    (row count or rowid sets differ)
  - a registered media file is missing on disk
  - no backup exists, or the newest backup is older than 72 h
warning (exit code 0)
  - media files on disk not referenced by any media row (orphans)
  - disk usage of the storage root >= cfg.disk_warn_pct
  - newest backup older than 26 h
  - session database missing
  - semantic index missing/unreadable, built with a different config/model
    file, or lagging the archive by more than 50 embeddable messages
Any unexpected exception inside a check (including environment/permission
errors, e.g. an unreadable media directory) is treated as critical
(fail-closed): doctor never reports healthy when a check could not run.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .backup import _list_backups  # same stamp parsing as retention
from .config import Config
from .semantic import index_status
from .store import disk_usage_pct

CRITICAL = "critical"
WARNING = "warning"

CORE_TABLES = ("messages", "chats", "media", "events")

# Backup freshness thresholds, measured on the filename stamp (UTC): backups
# are meant to run at least daily, so >26h means "a daily backup was missed"
# and >72h means "backups are effectively not happening".
BACKUP_WARN_HOURS = 26.0
BACKUP_CRITICAL_HOURS = 72.0
# Semantic index is refreshed by a 15-minute timer; allow a little lag before
# flagging it as behind the archive.
SEMANTIC_LAG_WARN = 50

_SAMPLE_LIMIT = 5
_TEMP_SUFFIXES = (".part", ".tmp")


# ------------------------------------------------------------------ helpers
def _issue(check: str, status: str, message: str) -> dict:
    return {"check": check, "status": status, "message": message}


def _fmt_bytes(n: int | None) -> str:
    if n is None:
        return "?"
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite snapshot strictly read-only."""
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    # Belt and braces: refuse every write even if something later tries one.
    conn.execute("PRAGMA query_only=ON")
    return conn


def _snapshot_database(db_path: Path, tmp_dir: Path) -> Path:
    """Copy the database into tmp_dir without creating files in the root.

    A clean WAL-mode database (no ``-wal`` file) is copied byte-for-byte. A
    live database (``-wal`` and ``-shm`` present) is snapshotted with the
    SQLite backup API from a mode=ro connection that only reads the existing
    sidecars. A leftover ``-wal`` without ``-shm`` (unclean shutdown) is copied
    with its WAL so recovery happens on the temporary copy, never in place.
    """
    dest = tmp_dir / "wparchive.sqlite"
    wal_path = Path(str(db_path) + "-wal")
    shm_path = Path(str(db_path) + "-shm")
    if not wal_path.exists():
        shutil.copyfile(db_path, dest)
        return dest
    if shm_path.exists():
        uri = db_path.resolve().as_uri() + "?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return dest
    shutil.copyfile(db_path, dest)
    shutil.copyfile(wal_path, Path(str(dest) + "-wal"))
    return dest


# ------------------------------------------------------------------- checks
def _check_database(
    cfg: Config, issues: list[dict], tmp_dir: Path,
) -> tuple[dict, sqlite3.Connection | None]:
    db_path = cfg.storage.db_path
    info: dict = {
        "path": str(db_path),
        "exists": None,
        "size_bytes": None,
        "wal_bytes": None,
        "quick_check": None,
        "foreign_key_violations": None,
        "error": None,
    }
    if not db_path.is_file():
        info["exists"] = False
        issues.append(_issue("database", CRITICAL, f"database not found: {db_path}"))
        return info, None
    info["exists"] = True
    info["size_bytes"] = _file_size(db_path)
    wal_path = Path(str(db_path) + "-wal")
    # no -wal file simply means nothing is pending in the WAL
    info["wal_bytes"] = _file_size(wal_path) if wal_path.exists() else 0
    try:
        snapshot = _snapshot_database(db_path, tmp_dir)
        conn = _connect_ro(snapshot)
    except (OSError, sqlite3.Error) as exc:
        info["error"] = f"cannot open read-only: {exc}"
        issues.append(_issue("database", CRITICAL, info["error"]))
        return info, None
    try:
        rows = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
        if rows == ["ok"]:
            info["quick_check"] = "ok"
        else:
            info["quick_check"] = "; ".join(rows[:_SAMPLE_LIMIT])
            issues.append(_issue(
                "database", CRITICAL, f"PRAGMA quick_check: {info['quick_check']}"))
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        info["foreign_key_violations"] = len(fk_rows)
        if fk_rows:
            tables = sorted({r[0] for r in fk_rows})
            issues.append(_issue(
                "database", CRITICAL,
                f"foreign_key_check: {len(fk_rows)} violation(s) "
                f"in {', '.join(tables)}"))
    except sqlite3.Error as exc:
        info["error"] = f"integrity check failed: {exc}"
        issues.append(_issue("database", CRITICAL, info["error"]))
        conn.close()
        return info, None
    return info, conn


def _check_counts(conn: sqlite3.Connection | None, issues: list[dict]) -> dict:
    counts = {name: None for name in CORE_TABLES}
    if conn is None:
        return counts
    try:
        present = {
            r[0] for r in
            conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error as exc:
        issues.append(_issue("counts", CRITICAL, f"cannot list tables: {exc}"))
        return counts
    for name in CORE_TABLES:
        if name not in present:
            issues.append(_issue("counts", CRITICAL, f"missing table '{name}'"))
            continue
        try:
            counts[name] = conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        except sqlite3.Error as exc:
            issues.append(_issue("counts", CRITICAL, f"cannot count '{name}': {exc}"))
    return counts


def _check_fts(
    conn: sqlite3.Connection | None,
    counts: dict,
    issues: list[dict],
) -> dict:
    info = {
        "present": None,
        "messages": counts.get("messages"),
        "indexed": None,
        "missing_in_index": None,
        "stale_in_index": None,
        "consistent": None,
    }
    if conn is None:
        return info
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'messages_fts'"
        ).fetchone()
    except sqlite3.Error as exc:
        issues.append(_issue("fts", CRITICAL, f"cannot inspect schema: {exc}"))
        return info
    if row is None:
        info["present"] = False
        issues.append(_issue(
            "fts", CRITICAL, "messages_fts (FTS5 search index) is missing"))
        return info
    info["present"] = True
    if info["messages"] is None:
        return info  # messages table already flagged by the counts check
    # The FTS5 virtual table answers COUNT(*) and rowid scans from the
    # CONTENT table (messages), so querying the vtab cannot detect desync.
    # The messages_fts_docsize shadow table IS the index's own row list;
    # compare it against messages.id. Plain SELECTs only — never the FTS5
    # 'integrity-check'/'rebuild' commands (those are INSERTs).
    try:
        has_docsize = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'messages_fts_docsize'"
        ).fetchone() is not None
        if has_docsize:
            info["indexed"] = conn.execute(
                "SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0]
            info["missing_in_index"] = conn.execute(
                "SELECT COUNT(*) FROM (SELECT id FROM messages"
                " EXCEPT SELECT rowid FROM messages_fts_docsize)").fetchone()[0]
            info["stale_in_index"] = conn.execute(
                "SELECT COUNT(*) FROM (SELECT rowid FROM messages_fts_docsize"
                " EXCEPT SELECT id FROM messages)").fetchone()[0]
        else:
            # Non-default FTS5 config (columnsize=0): no per-row index state
            # exists to compare, so only the (weak, content-backed) vtab
            # count is available.
            info["indexed"] = conn.execute(
                "SELECT COUNT(*) FROM messages_fts").fetchone()[0]
            info["missing_in_index"] = 0
            info["stale_in_index"] = 0
    except sqlite3.Error as exc:
        issues.append(_issue("fts", CRITICAL, f"FTS index unreadable: {exc}"))
        return info
    info["consistent"] = (
        info["indexed"] == info["messages"]
        and not info["missing_in_index"]
        and not info["stale_in_index"]
    )
    if not info["consistent"]:
        issues.append(_issue(
            "fts", CRITICAL,
            f"FTS index out of sync: {info['indexed']} indexed row(s) vs "
            f"{info['messages']} message(s) "
            f"({info['missing_in_index']} missing from index, "
            f"{info['stale_in_index']} stale in index)"))
    return info


def _check_media(
    conn: sqlite3.Connection | None,
    cfg: Config,
    issues: list[dict],
) -> tuple[dict, set[str]]:
    """Verify registered media files exist; return (info, referenced paths)."""
    info = {"registered": None, "missing": None, "missing_samples": []}
    referenced: set[str] = set()
    if conn is None:
        return info, referenced
    try:
        present = {
            r[0] for r in
            conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "media" not in present:
            return info, referenced  # already flagged by the counts check
        rows = conn.execute("SELECT sha256, path FROM media").fetchall()
    except sqlite3.Error as exc:
        issues.append(_issue("media", CRITICAL, f"cannot read media table: {exc}"))
        return info, referenced
    info["registered"] = len(rows)
    missing: list[str] = []
    for sha, stored_path in rows:
        resolved = cfg.storage.resolve_media_path(stored_path)
        referenced.add(os.path.abspath(str(resolved)))
        if not resolved.is_file():
            missing.append(str(sha))
    info["missing"] = len(missing)
    info["missing_samples"] = missing[:_SAMPLE_LIMIT]
    if missing:
        issues.append(_issue(
            "media", CRITICAL,
            f"{len(missing)} of {len(rows)} registered media file(s) missing "
            f"on disk (e.g. sha256 {', '.join(info['missing_samples'])})"))
    return info, referenced


def _check_orphans(
    cfg: Config,
    referenced: set[str],
    issues: list[dict],
) -> dict:
    info = {"count": None, "total_bytes": None, "samples": []}
    media_dir = cfg.storage.media_dir
    if not media_dir.is_dir():
        info["count"] = 0
        info["total_bytes"] = 0
        return info
    orphans: list[tuple[str, int]] = []
    total = 0
    for path in sorted(media_dir.rglob("*")):
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        name = path.name
        if name.endswith(_TEMP_SUFFIXES) or name.startswith("."):
            continue  # in-flight download parts / temp files
        if os.path.abspath(str(path)) in referenced:
            continue
        size = _file_size(path) or 0
        orphans.append((name, size))
        total += size
    info["count"] = len(orphans)
    info["total_bytes"] = total
    info["samples"] = [name for name, _ in orphans[:_SAMPLE_LIMIT]]
    if orphans:
        issues.append(_issue(
            "orphan_media", WARNING,
            f"{len(orphans)} file(s) in media/ not referenced by the database "
            f"({_fmt_bytes(total)}, e.g. {', '.join(info['samples'])})"))
    return info


def _check_disk(cfg: Config, issues: list[dict]) -> dict:
    info = {"used_percent": None, "warn_percent": cfg.disk_warn_pct}
    try:
        pct = disk_usage_pct(cfg.storage.root)
    except OSError as exc:
        issues.append(_issue("disk", CRITICAL, f"cannot stat storage root: {exc}"))
        return info
    info["used_percent"] = round(pct, 1)
    if pct >= cfg.disk_warn_pct:
        issues.append(_issue(
            "disk", WARNING,
            f"storage root is {info['used_percent']}% used "
            f"(>= {cfg.disk_warn_pct}% threshold)"))
    return info


def _check_backups(cfg: Config, now: datetime, issues: list[dict]) -> dict:
    backup_dir = cfg.storage.backup_dir
    info = {
        "dir": str(backup_dir),
        "count": 0,
        "newest_at": None,
        "age_hours": None,
        "warn_after_hours": BACKUP_WARN_HOURS,
        "critical_after_hours": BACKUP_CRITICAL_HOURS,
    }
    entries: list[tuple[datetime, Path]] = []
    if backup_dir.is_dir():
        try:
            entries = _list_backups(backup_dir)
        except OSError as exc:
            issues.append(_issue(
                "backups", WARNING, f"cannot list backup dir: {exc}"))
            return info
    info["count"] = len(entries)
    if not entries:
        issues.append(_issue(
            "backups", CRITICAL,
            f"no backups found in {backup_dir} (run: wparchive backup)"))
        return info
    newest_dt, newest_path = entries[-1]
    age_hours = max(0.0, (now - newest_dt).total_seconds() / 3600.0)
    info["newest_at"] = newest_dt.isoformat()
    info["age_hours"] = round(age_hours, 2)
    if age_hours > BACKUP_CRITICAL_HOURS:
        issues.append(_issue(
            "backups", CRITICAL,
            f"newest backup {newest_path.name} is {age_hours:.1f}h old "
            f"(> {BACKUP_CRITICAL_HOURS:.0f}h)"))
    elif age_hours > BACKUP_WARN_HOURS:
        issues.append(_issue(
            "backups", WARNING,
            f"newest backup {newest_path.name} is {age_hours:.1f}h old "
            f"(> {BACKUP_WARN_HOURS:.0f}h)"))
    return info


def _check_session(cfg: Config, issues: list[dict]) -> dict:
    path = cfg.session_db_path
    info = {"path": str(path), "exists": path.is_file(), "size_bytes": None}
    if info["exists"]:
        info["size_bytes"] = _file_size(path)
    else:
        issues.append(_issue(
            "session", WARNING,
            f"session database missing ({path}); "
            "re-linking WhatsApp requires a new QR scan"))
    return info


def _check_semantic(
    cfg: Config,
    conn: sqlite3.Connection | None,
    issues: list[dict],
) -> dict:
    """Read-only semantic index status (SQLite index opened mode=ro)."""
    info = {
        "enabled": bool(cfg.semantic.enabled),
        "built": False,
        "indexed_messages": 0,
        "eligible_messages": None,
        "stale_config": False,
        "indexed_at": None,
    }
    if not cfg.semantic.enabled:
        return info
    try:
        status = index_status(cfg)
    except Exception as exc:  # noqa: BLE001 - optional feature, report not crash
        issues.append(_issue(
            "semantic", WARNING,
            f"semantic index status unreadable: {type(exc).__name__}: {exc}"))
        return info
    info.update(status)
    info["enabled"] = True
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM messages "
                "WHERE TRIM(COALESCE(text, '')) != '' "
                "OR TRIM(COALESCE(caption, '')) != ''"
            ).fetchone()
            info["eligible_messages"] = int(row[0])
        except sqlite3.Error as exc:
            issues.append(_issue(
                "semantic", WARNING,
                f"cannot count embeddable messages: {exc}"))
    if not info.get("built"):
        issues.append(_issue(
            "semantic", WARNING,
            "semantic index is not built or unreadable; "
            "run: wparchive semantic-index"))
    elif info.get("stale_config"):
        issues.append(_issue(
            "semantic", WARNING,
            "semantic index was built with different semantic config/model file; "
            "run: wparchive semantic-index --rebuild"))
    elif (
        info["eligible_messages"] is not None
        and info["eligible_messages"] - int(info.get("indexed_messages") or 0)
        > SEMANTIC_LAG_WARN
    ):
        issues.append(_issue(
            "semantic", WARNING,
            f"semantic index lags archive: {info.get('indexed_messages', 0)} indexed "
            f"vs {info['eligible_messages']} embeddable message(s); "
            "run: wparchive semantic-index"))
    return info


# -------------------------------------------------------------------- main
def run_doctor(cfg: Config, now: datetime | None = None) -> dict:
    """Run every check and return the full report (JSON-serializable dict).

    Never raises for tool/IO problems: an unexpected error inside a check
    becomes a critical issue in the report instead of a traceback.
    """
    now = now or datetime.now(UTC)
    issues: list[dict] = []

    def guarded(name: str, fn, default, *args):
        # Fail closed: an unexpected error (including environment/permission
        # problems) is critical so doctor never calls an unchecked archive
        # healthy.
        try:
            return fn(*args)
        except Exception as exc:  # noqa: BLE001 - doctor must never crash
            issues.append(_issue(
                name, CRITICAL, f"check failed: {type(exc).__name__}: {exc}"))
            return default

    tmp = tempfile.TemporaryDirectory(
        prefix="wparchive-doctor-", ignore_cleanup_errors=True)
    db_info, conn = guarded(
        "database", _check_database,
        ({"path": str(cfg.storage.db_path), "exists": None, "size_bytes": None,
          "wal_bytes": None, "quick_check": None,
          "foreign_key_violations": None, "error": None}, None),
        cfg, issues, Path(tmp.name),
    )
    try:
        counts = guarded(
            "counts", _check_counts, {n: None for n in CORE_TABLES}, conn, issues)
        fts = guarded(
            "fts", _check_fts,
            {"present": None, "messages": counts.get("messages"),
             "indexed": None, "missing_in_index": None,
             "stale_in_index": None, "consistent": None},
            conn, counts, issues)
        media, referenced = guarded(
            "media", _check_media,
            ({"registered": None, "missing": None, "missing_samples": []}, set()),
            conn, cfg, issues)
        orphans = guarded(
            "orphan_media", _check_orphans,
            {"count": None, "total_bytes": None, "samples": []},
            cfg, referenced, issues)
        disk = guarded(
            "disk", _check_disk,
            {"used_percent": None, "warn_percent": cfg.disk_warn_pct},
            cfg, issues)
        backups = guarded(
            "backups", _check_backups,
            {"dir": str(cfg.storage.backup_dir), "count": 0, "newest_at": None,
             "age_hours": None, "warn_after_hours": BACKUP_WARN_HOURS,
             "critical_after_hours": BACKUP_CRITICAL_HOURS},
            cfg, now, issues)
        session = guarded(
            "session", _check_session,
            {"path": str(cfg.session_db_path), "exists": False, "size_bytes": None},
            cfg, issues)
        semantic = guarded(
            "semantic", _check_semantic,
            {"enabled": bool(cfg.semantic.enabled), "built": False,
             "indexed_messages": 0, "eligible_messages": None,
             "stale_config": False, "indexed_at": None},
            cfg, conn, issues)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        tmp.cleanup()

    critical = sum(1 for i in issues if i["status"] == CRITICAL)
    warnings = sum(1 for i in issues if i["status"] == WARNING)
    return {
        "checked_at": now.isoformat(),
        "storage_root": str(cfg.storage.root),
        "database": db_info,
        "counts": counts,
        "fts": fts,
        "media_files": media,
        "orphan_media": orphans,
        "disk": disk,
        "backups": backups,
        "session_db": session,
        "semantic": semantic,
        "issues": issues,
        "critical": critical,
        "warnings": warnings,
        "healthy": critical == 0,
    }


def render_text(report: dict) -> str:
    """Human-readable one-page report (stdout for `wparchive doctor`)."""
    lines = [f"wparchive doctor — {report['storage_root']}"]
    db = report["database"]
    if db["exists"] is False:
        lines.append(f"database : MISSING ({db['path']})")
    elif db["exists"] is None:
        lines.append(f"database : unknown ({db['path']})")
    elif db["error"]:
        lines.append(f"database : ERROR ({db['error']})")
    elif db["quick_check"] == "ok":
        lines.append(
            f"database : ok (quick_check ok, fk violations "
            f"{db['foreign_key_violations']}, {_fmt_bytes(db['size_bytes'])}, "
            f"wal {_fmt_bytes(db['wal_bytes'])})")
    else:
        lines.append(f"database : PROBLEM (quick_check {db['quick_check']!r})")

    counts = report["counts"]
    if all(v is None for v in counts.values()):
        lines.append("counts   : unavailable (database missing or unreadable)")
    else:
        lines.append("counts   : " + ", ".join(f"{k}={v}" for k, v in counts.items()))

    fts = report["fts"]
    if fts["present"] is None:
        lines.append("fts      : unavailable")
    elif fts["present"] is False:
        lines.append("fts      : MISSING (messages_fts not found)")
    elif fts["consistent"] is True:
        lines.append(f"fts      : ok ({fts['indexed']} indexed / "
                     f"{fts['messages']} messages)")
    elif fts["consistent"] is False:
        lines.append(f"fts      : OUT OF SYNC ({fts['indexed']} indexed / "
                     f"{fts['messages']} messages)")
    else:
        lines.append("fts      : unavailable")

    media = report["media_files"]
    if media["registered"] is None:
        lines.append("media    : unavailable")
    else:
        lines.append(f"media    : {media['registered']} registered, "
                     f"{media['missing']} missing")

    orphans = report["orphan_media"]
    if orphans["count"] is None:
        lines.append("orphans  : unavailable")
    else:
        lines.append(f"orphans  : {orphans['count']} "
                     f"({_fmt_bytes(orphans['total_bytes'])})")

    disk = report["disk"]
    if disk["used_percent"] is None:
        lines.append("disk     : unknown")
    else:
        lines.append(f"disk     : {disk['used_percent']}% used "
                     f"(warn at {disk['warn_percent']}%)")

    backups = report["backups"]
    if backups["count"]:
        lines.append(
            f"backups  : {backups['count']} backup(s), newest "
            f"{backups['age_hours']}h old (warn >{backups['warn_after_hours']:.0f}h, "
            f"critical >{backups['critical_after_hours']:.0f}h)")
    else:
        lines.append("backups  : none found")

    session = report["session_db"]
    if session["exists"]:
        lines.append(f"session  : ok ({_fmt_bytes(session['size_bytes'])})")
    else:
        lines.append("session  : missing")

    semantic = report.get("semantic") or {}
    if semantic.get("enabled") is False:
        lines.append("semantic : disabled")
    elif semantic.get("built") and semantic.get("stale_config"):
        lines.append("semantic : STALE CONFIG (rebuild: wparchive semantic-index --rebuild)")
    elif semantic.get("built"):
        eligible = semantic.get("eligible_messages")
        extra = f" / {eligible} embeddable" if eligible is not None else ""
        lines.append(
            f"semantic : ok ({semantic.get('indexed_messages', 0)}{extra} indexed, "
            f"{semantic.get('model')}, {semantic.get('dimensions')}d)")
    else:
        lines.append("semantic : not built")

    verdict = "HEALTHY" if report["healthy"] else "UNHEALTHY"
    lines.append(f"result   : {verdict} ({report['critical']} critical, "
                 f"{report['warnings']} warning(s))")
    for item in report["issues"]:
        lines.append(f"  [{item['status']}] {item['check']}: {item['message']}")
    return "\n".join(lines)
