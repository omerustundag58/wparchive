"""Entry point: python -m wparchive {run|web|export|backup|init|sync-names|db-optimize}

Log policy: message content and full phone numbers are NEVER written to the
logs (journald) — jids are masked, media is referenced by sha256/kind only.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Config, ensure_dirs, load_config
from .normalize import mask_jid, parse_iso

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


WEB_UNIT = "wparchive-web.service"


def _systemctl_user(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        text=True, capture_output=True, timeout=timeout, check=False,
    )


def cmd_web(cfg: Config, action: str = "run") -> int:
    if action in {"start", "stop", "restart", "status"}:
        return _cmd_web_service(cfg, action)
    from .web import run_web

    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        run_web(cfg, store)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


def _cmd_web_service(cfg: Config, action: str) -> int:
    url = f"http://{cfg.web.host}:{cfg.web.port}"
    try:
        if action == "status":
            proc = _systemctl_user("is-active", WEB_UNIT)
            state = (proc.stdout or "").strip() or "unknown"
            enabled = _systemctl_user("is-enabled", WEB_UNIT)
            autostart = (enabled.stdout or "").strip() or "unknown"
            if state == "active":
                print(f"web ui: active ({url}, autostart: {autostart})")
                return 0
            print(f"web ui: {state} (autostart: {autostart})")
            return 1
        proc = _systemctl_user(action, WEB_UNIT)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            print(f"web {action} failed: {detail or f'systemctl rc={proc.returncode}'}",
                  file=sys.stderr)
            return 1
    except FileNotFoundError:
        print("systemctl not found; use 'wparchive web' to run in the foreground",
              file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print(f"web {action} timed out waiting for systemd", file=sys.stderr)
        return 1
    if action == "stop":
        print("web ui stopped")
    elif action == "start":
        print(f"web ui started: {url}")
    else:
        print(f"web ui restarted: {url}")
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
            earliest = store.earliest_message_sent_at()
            first_dt = parse_iso(earliest) if earliest else None
            if first_dt is not None:
                day = first_dt.astimezone().date()
                today = datetime.now(UTC).astimezone().date()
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
        from .backup import maintain_backups

        try:
            stats = maintain_backups(
                cfg.storage.backup_dir,
                keep_last=cfg.storage.backup_keep_last,
                keep_daily=cfg.storage.backup_keep_daily,
                keep_weekly=cfg.storage.backup_keep_weekly,
            )
        except Exception as exc:  # noqa: BLE001 - retention must not fail backup
            logging.getLogger("wparchive").warning(
                "backup retention failed: %s: %s", type(exc).__name__, exc
            )
            stats = {"kept": None, "compressed": None, "deleted": None}
        print(
            f"backup written: {dest} "
            f"(kept={stats['kept']} compressed={stats['compressed']} "
            f"deleted={stats['deleted']})"
        )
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


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


_MSG_KIND_CHOICES = [
    "media", "text", "audio", "document", "image", "video", "sticker",
    "reaction", "poll", "location", "contact", "other",
]


def _has_media_flag(value: str) -> bool | None:
    return None if value == "any" else value == "yes"


def _message_line(row: dict) -> str:
    when = (row.get("sent_at_local") or row.get("sent_at") or "?")[:19].replace("T", " ")
    sender = row.get("sender_name") or (
        mask_jid(row.get("sender_jid")) if row.get("sender_jid") else "?"
    )
    chat = row.get("chat_name") or (
        mask_jid(row.get("chat_jid")) if row.get("chat_jid") else row.get("chat_id", "?")
    )
    body = row.get("text") or row.get("caption") or ""
    body = " ".join(str(body).split())
    if len(body) > 200:
        body = body[:197] + "..."
    flag = " [SILINDI]" if row.get("is_deleted") else ""
    score = ""
    if row.get("hybrid_score") is not None:
        parts = [f"rrf {float(row['hybrid_score']):.3f}"]
        if row.get("fts_rank") is not None:
            parts.append(f"fts #{int(row['fts_rank'])}")
        if row.get("semantic_rank") is not None:
            sem = row.get("semantic_score")
            parts.append(
                f"anlamsal #{int(row['semantic_rank'])}"
                + (f" {float(sem):.2f}" if sem is not None else "")
            )
        score = f" ({', '.join(parts)})"
    elif row.get("score") is not None:
        score = f" ({float(row['score']):.3f})"
    return f"{when} [{row.get('kind')}] {chat} / {sender}{flag}{score}: {body}"


def cmd_search(cfg: Config, args) -> int:
    from .semantic import SemanticUnavailable
    from .service import ArchiveService

    store = _open_store(cfg)
    service = ArchiveService(store, cfg)
    try:
        deleted = None if args.deleted == "any" else bool(int(args.deleted))
        try:
            if getattr(args, "hybrid", False):
                data = service.hybrid_search(
                    q=args.q or "", chat=args.chat, sender=args.sender,
                    date_from=args.date_from, date_to=args.date_to,
                    deleted=deleted, kind=args.kind, msg_kind=args.msg_kind,
                    has_media=_has_media_flag(args.with_media),
                    page=args.page, page_size=args.page_size,
                    min_score=getattr(args, "min_score", None),
                    view=args.view,
                    include_reactions=args.include_reactions,
                )
            elif getattr(args, "semantic", False):
                data = service.semantic_search(
                    q=args.q or "", chat=args.chat, sender=args.sender,
                    date_from=args.date_from, date_to=args.date_to,
                    deleted=deleted, kind=args.kind, msg_kind=args.msg_kind,
                    has_media=_has_media_flag(args.with_media),
                    page=args.page, page_size=args.page_size,
                    min_score=getattr(args, "min_score", None),
                    view=args.view,
                    include_reactions=args.include_reactions,
                )
            else:
                data = service.search(
                    q=args.q, chat=args.chat, sender=args.sender,
                    date_from=args.date_from, date_to=args.date_to,
                    deleted=deleted, kind=args.kind, msg_kind=args.msg_kind,
                    has_media=_has_media_flag(args.with_media),
                    page=args.page, page_size=args.page_size,
                    view=args.view,
                    include_reactions=args.include_reactions,
                )
        except (SemanticUnavailable, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(data)
        else:
            extra = ""
            if data.get("mode") == "semantic":
                extra = f" · anlamsal ({data['model']})"
            elif data.get("mode") == "hybrid":
                extra = f" · hibrit ({data['model']})"
                if not data.get("semantic_available", True):
                    extra += " · anlamsal indeks yok"
            print(f"{data['total']} result(s), page {data['page']} "
                  f"({data['count']} shown){extra}")
            for row in data["results"]:
                print(_message_line(row))
        return 0
    finally:
        service.close()
        store.close()


def cmd_semantic_index(cfg: Config, args) -> int:
    from .semantic import SemanticUnavailable, build_index

    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        last = [0]

        def progress(done: int, total: int) -> None:
            if args.quiet:
                return
            if done == total or done - last[0] >= 500:
                logging.getLogger("wparchive").info(
                    "semantic index: %d/%d embedded", done, total
                )
                last[0] = done

        try:
            stats = build_index(
                store, cfg, rebuild=args.rebuild,
                batch_size=args.batch_size, progress=progress,
            )
        except (SemanticUnavailable, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(stats)
        elif not args.quiet:
            print(
                f"semantic index: {stats['embedded']} embedded, "
                f"{stats['existing']} unchanged, {stats['stale_removed']} removed, "
                f"{stats['indexed']} total ({stats['model']}, {stats['dimensions']}d)"
            )
        return 0
    finally:
        store.close()


def cmd_chats(cfg: Config, args) -> int:
    from .service import ArchiveService, to_local_iso

    store = _open_store(cfg)
    try:
        service = ArchiveService(store, cfg)
        data = service.list_chats(kind=args.kind)
        if args.json:
            _print_json(data)
        else:
            for c in data["chats"]:
                name = c.get("name") or mask_jid(c.get("jid"))
                last = (to_local_iso(c.get("last_at"), service.tz)
                        or c.get("last_at") or "?")[:19].replace("T", " ")
                print(f"{c['id']:>4} [{c.get('kind') or '?'}] {c.get('n_messages', 0):>6} "
                      f"{last}  {name}")
        return 0
    finally:
        store.close()


def cmd_messages(cfg: Config, args) -> int:
    from .service import ArchiveService

    store = _open_store(cfg)
    try:
        try:
            data = ArchiveService(store, cfg).get_chat_messages(
                args.chat_id, page=args.page, page_size=args.page_size,
                msg_kind=args.msg_kind,
                has_media=_has_media_flag(args.with_media),
                view=args.view,
                include_reactions=args.include_reactions,
            )
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        chat = data["chat"]
        for row in data["messages"]:
            # compact rows leave chat fields to the chat header; fill them
            # so both the JSON and text outputs are self-contained
            row.setdefault("chat_jid", chat.get("jid"))
            row.setdefault("chat_name", chat.get("name"))
            row.setdefault("chat_kind", chat.get("kind"))
        if args.json:
            _print_json(data)
        else:
            print(f"chat {chat['id']}: {chat.get('name') or mask_jid(chat.get('jid'))}")
            for row in data["messages"]:
                print(_message_line(row))
        return 0
    finally:
        store.close()


def cmd_digest(cfg: Config, args) -> int:
    """What's-new digest: one-line summaries since a time or cursor."""
    from .service import ArchiveService

    store = _open_store(cfg)
    try:
        try:
            data = ArchiveService(store, cfg).digest(
                since=args.since, until=args.until,
                chat=args.chat, chats=args.chats or None,
                kinds=args.msg_kind, max_chars=args.max_chars,
                include_reactions=args.include_reactions,
                since_message_id=args.since_message_id,
                limit=args.limit,
            )
        except (LookupError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(data)
        else:
            scope = ", ".join(
                c.get("name") or c.get("jid") or str(c.get("id"))
                for c in data["chats"]
            ) or "all chats"
            print(f"digest: {data['total']} message(s) since "
                  f"{data['since'] or data['since_message_id'] or 'the beginning'} "
                  f"· {scope}"
                  + (" (truncated)" if data["truncated"] else ""))
            for line in data["lines"]:
                print(line)
        return 0
    finally:
        store.close()


def cmd_resolve_chat(cfg: Config, args) -> int:
    """Fuzzy chat name/jid/id resolution (read-only)."""
    from .service import ArchiveService

    store = _open_store(cfg)
    try:
        try:
            data = ArchiveService(store, cfg).resolve_chat(args.query, limit=args.limit)
        except (LookupError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(data)
        else:
            for m in data["matches"]:
                last = (m.get("last_at_local") or m.get("last_at") or "?")[:19]
                print(f"{m['id']:>4} [{m.get('kind') or '?'}] "
                      f"{m.get('n_messages', 0):>6} {last.replace('T', ' ')}  "
                      f"{m.get('display_name')}")
        return 0
    finally:
        store.close()


def _evidence_line(ev: dict) -> str:
    """One human-readable line for an ask() evidence citation."""
    etype = str(ev.get("type") or "message")
    if etype == "task":
        when = ev.get("due_date") or ev.get("due_local") or "-"
        chat = f" @{ev['source_chat_name']}" if ev.get("source_chat_name") else ""
        return f"[görev] {ev.get('title') or '?'} (bitiş {when}{chat})"
    when = (ev.get("sent_at_local") or ev.get("sent_at") or "?")[:19].replace("T", " ")
    sender = ev.get("sender_name") or (
        mask_jid(ev.get("sender_jid")) if ev.get("sender_jid") else "?"
    )
    chat = ev.get("chat_name") or ev.get("chat_id") or "?"
    body = ev.get("text") or ev.get("snippet") or ev.get("caption") or ""
    body = " ".join(str(body).split())
    if len(body) > 200:
        body = body[:197] + "..."
    tag = {"media": "[medya] "}.get(etype, "")
    flag = " [SILINDI]" if ev.get("is_deleted") else ""
    return f"{tag}{when} {chat} / {sender}{flag}: {body}"


def cmd_ask(cfg: Config, args) -> int:
    """Deterministic natural-language QA over the archive (read-only)."""
    from .ask import ask
    from .service import ArchiveService

    store = _open_store(cfg)
    service = ArchiveService(store, cfg)
    try:
        try:
            data = ask(
                service, args.question,
                chat=args.chat, kind=args.kind, msg_kind=args.msg_kind,
                sender=args.sender, max_evidence=args.max_evidence,
                include_deleted=args.deleted == "1",
            )
        except (LookupError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(data)
        else:
            print(data["answer"])
            evidence = data.get("evidence") or []
            if evidence:
                print(f"\nkanıt ({len(evidence)}):")
                for i, ev in enumerate(evidence, 1):
                    print(f"  {i}. {_evidence_line(ev)}")
        return 0
    finally:
        service.close()
        store.close()


def cmd_briefing(cfg: Config, args) -> int:
    """Turkish daily/weekly briefing (read-only; --save writes its sidecar)."""
    from .briefings import build_briefing, render_briefing_text, save_briefing
    from .service import ArchiveService

    store = _open_store(cfg)
    service = ArchiveService(store, cfg)
    try:
        try:
            data = build_briefing(
                service, args.period, date=args.date, timezone=args.timezone,
            )
            saved = save_briefing(service, data) if args.save else None
        except (LookupError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json({**data, "saved": saved} if saved else data)
        else:
            print(render_briefing_text(data))
            if saved:
                print(f"kaydedildi: {saved['path']} (id {saved['id']})")
        return 0
    finally:
        service.close()
        store.close()


def cmd_profile(cfg: Config, args) -> int:
    """Extractive person/chat/topic profiles & timelines (read-only)."""
    from .profiles import (
        chat_profile,
        person_profile,
        render_profile_text,
        topic_timeline,
    )
    from .service import ArchiveService

    store = _open_store(cfg)
    service = ArchiveService(store, cfg)
    try:
        try:
            if args.profile_action == "person":
                data = person_profile(
                    service, args.sender, limit=args.limit,
                    timezone=args.timezone,
                )
            elif args.profile_action == "chat":
                data = chat_profile(
                    service, args.chat, limit=args.limit,
                    timezone=args.timezone,
                )
            else:
                data = topic_timeline(
                    service, args.keywords, limit=args.limit,
                    timezone=args.timezone, chat=args.chat,
                )
        except (LookupError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(data)
        else:
            print(render_profile_text(data))
        return 0
    finally:
        service.close()
        store.close()


def cmd_stats(cfg: Config, args) -> int:
    from .service import ArchiveService

    store = _open_store(cfg)
    try:
        data = ArchiveService(store, cfg).stats()
        if args.json:
            _print_json(data)
        else:
            media = data["media"]
            print(f"messages: {data['messages']}")
            print(f"chats: {data['chats']}")
            print(f"deleted messages: {data['deleted_messages']}")
            print(f"earliest message: {data['earliest_message'] or '-'}")
            print(f"latest message: {data['latest_message'] or '-'}")
            print(
                f"media: {media['count']} file(s), "
                f"{media['orig_bytes']} -> {media['stored_bytes']} bytes"
            )
            print(f"database: {data['database_bytes']} bytes")
            print(f"disk used: {data['disk_used_percent']}%")
            sem = data.get("semantic") or {}
            if sem.get("built"):
                print(
                    f"semantic index: {sem.get('indexed_messages', 0)} message(s) "
                    f"({sem.get('model')}, {sem.get('dimensions')}d)"
                )
            else:
                print("semantic index: not built")
        return 0
    finally:
        store.close()


def cmd_doctor(cfg: Config, args) -> int:
    """Strictly read-only health check on a temp DB snapshot; creates no files."""
    from .doctor import render_text, run_doctor

    report = run_doctor(cfg)
    if args.json:
        _print_json(report)
    else:
        print(render_text(report))
    return 0 if report["healthy"] else 1


def cmd_mcp(cfg: Config, args) -> int:
    from .mcp_server import run_mcp

    ensure_dirs(cfg)
    store = _open_store(cfg)
    try:
        run_mcp(cfg, store, transport=args.transport,
                host=args.host, port=args.port)
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        store.close()



def cmd_extract(cfg: Config, args) -> int:
    from .extract import ExtractionError, extraction_status, run_extraction

    ensure_dirs(cfg)
    try:
        stats = run_extraction(
            main_db_path=cfg.storage.db_path,
            storage=cfg.storage,
            extract_db_path=cfg.storage.extract_db_path,
            config=cfg.extract,
            limit=args.limit,
            force=args.force,
            retry_errors=args.retry_errors,
            shas=[args.sha] if args.sha else None,
        )
    except (ExtractionError, FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        _print_json(stats)
    elif not args.quiet:
        print(
            f"extract: processed={stats.get('processed', 0)} ok={stats.get('ok', 0)} "
            f"empty={stats.get('empty', 0)} errors={stats.get('errors', 0)} "
            f"skipped={stats.get('skipped', 0)} missing={stats.get('missing', 0)}"
        )
        if stats.get("disabled"):
            print("extract: disabled in config")
    return 0


def cmd_search_media(cfg: Config, args) -> int:
    from .service import ArchiveService

    store = _open_store(cfg)
    try:
        try:
            data = ArchiveService(store, cfg).search_media_text(
                args.q, page=args.page, page_size=args.page_size,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            _print_json(data)
        else:
            print(f"{data['total']} media text result(s), page {data['page']} ({data['count']} shown)")
            for row in data["results"]:
                text = " ".join(str(row.get("text") or "").split())
                print(f"- [{row.get('kind')}] {row['sha256'][:12]} {text[:180]}")
                for msg in row.get("messages") or []:
                    print("   " + _message_line(msg))
        return 0
    finally:
        store.close()


def cmd_tasks(cfg: Config, args) -> int:
    from .service import ArchiveService
    from .tasks import (
        add_task, extract_tasks, render_tasks_text, set_task_status,
    )

    action = args.tasks_action
    if action in ("extract", "add", "done", "dismiss"):
        ensure_dirs(cfg)
    if action == "extract":
        try:
            stats = extract_tasks(
                main_db_path=cfg.storage.db_path,
                tasks_db_path=cfg.storage.tasks_db_path,
                config=cfg.tasks,
                since_id=args.since,
                limit=args.limit,
                force=args.force,
                dry_run=args.dry_run,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        candidates = stats.get("candidates") or []
        summary = {k: v for k, v in stats.items() if k != "candidates"}
        summary["candidates_count"] = len(candidates)
        if args.json:
            _print_json(summary)
        else:
            print(
                f"tasks: scanned={stats['scanned']} candidates={len(candidates)} "
                f"inserted={stats['inserted']} duplicates={stats['duplicates_skipped']} "
                f"cursor={stats['cursor_from']}->{stats['cursor_to']}"
                + (" (dry-run)" if stats.get("dry_run") else "")
            )
        return 0
    if action == "add":
        try:
            task = add_task(
                cfg.storage.tasks_db_path, args.title, details=args.details,
                due_date=args.due_date, due_at=args.due_at, all_day=args.all_day,
                timezone=cfg.tasks.timezone,
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        _print_json(task) if args.json else print(f"task {task['id']}: {task['title']}")
        return 0
    if action in ("done", "dismiss"):
        status = "done" if action == "done" else "dismissed"
        try:
            task = set_task_status(cfg.storage.tasks_db_path, args.id, status)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if task is None:
            print(f"task {args.id} not found", file=sys.stderr)
            return 1
        _print_json(task) if args.json else print(f"task {task['id']}: {task['status']}")
        return 0
    store = _open_store(cfg)
    try:
        svc = ArchiveService(store, cfg)
        if action == "list":
            status = None if args.status == "all" else args.status
            data = svc.list_tasks(status=status, search=args.search, limit=args.limit, offset=args.offset)
        elif action == "upcoming":
            data = svc.upcoming_tasks(days=args.days, include_overdue=not args.no_overdue,
                                      include_undated=args.include_undated)
        elif action == "due":
            data = svc.due_tasks(window_minutes=args.window)
        else:
            data = svc.task_stats()
        if args.json:
            _print_json(data)
        elif action in ("upcoming", "due"):
            tasks = data.get("tasks") or []
            print(render_tasks_text(tasks) if tasks else "no tasks")
        elif action == "list":
            tasks = data.get("tasks") or []
            if not data.get("built"):
                print("task store not built yet (run: wparchive tasks extract)")
            elif not tasks:
                print("no tasks")
            else:
                for t in tasks:
                    print(f"{t['id']:>4} [{t.get('status')}] {t.get('due_date') or t.get('due_at') or '-'}  {t.get('title')}")
        else:
            print(f"tasks: pending={data.get('pending', 0)} done={data.get('done', 0)} "
                  f"dismissed={data.get('dismissed', 0)} overdue={data.get('overdue', 0)}")
        return 0
    finally:
        store.close()

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wparchive", description="read-only WhatsApp archive")
    parser.add_argument("-c", "--config", default=None, help="path to config.toml")
    parser.add_argument("--version", action="version", version="wparchive 1.0.0")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="run the archiver (connects to WhatsApp)")
    p_run.add_argument("--show-qr", action="store_true", help="print QR to terminal too")

    p_web = sub.add_parser(
        "web", help="run or control the search web UI (start/stop/restart/status)"
    )
    p_web.add_argument(
        "web_action", nargs="?", default="run",
        choices=["run", "start", "stop", "restart", "status"],
        help="run in foreground (default) or control wparchive-web.service",
    )
    sub.add_parser("init", help="create storage directories and database schema")

    p_exp = sub.add_parser("export", help="generate Markdown dumps")
    p_exp.add_argument("--days", type=int, default=2, help="last N days (default 2)")
    p_exp.add_argument("--date", default=None, help="export a single day (YYYY-MM-DD)")
    p_exp.add_argument("--all", action="store_true", dest="all_days", help="export all days")

    sub.add_parser("backup", help="snapshot the SQLite database to backup/")
    sub.add_parser("sync-names", help="backfill contact/chat/sender names from the WhatsApp session store")
    sub.add_parser("db-optimize", help="one-off maintenance: merge FTS index b-trees, checkpoint WAL")

    p_doctor = sub.add_parser(
        "doctor", help="run read-only health checks (never writes to the archive)"
    )
    p_doctor.add_argument("--json", action="store_true", help="output JSON")

    p_search = sub.add_parser("search", help="search archived messages (read-only)")
    p_search.add_argument("q", nargs="?", default=None, help="search words")
    p_search.add_argument("--chat", default=None, help="chat id or jid")
    p_search.add_argument("--sender", default=None, help="sender jid or name substring")
    p_search.add_argument("--from", dest="date_from", default=None,
                          help="start date (YYYY-MM-DD = local day, or full ISO)")
    p_search.add_argument("--to", dest="date_to", default=None,
                          help="end date (YYYY-MM-DD = local day, or full ISO)")
    p_search.add_argument("--deleted", choices=["any", "0", "1"], default="any",
                          help="filter deleted originals (default any)")
    p_search.add_argument("--kind", choices=["group", "dm", "channel", "status", "other"],
                          default=None, help="chat kind filter")
    p_search.add_argument("--type", dest="msg_kind", choices=_MSG_KIND_CHOICES,
                          action="append", default=None,
                          help="message kind filter, repeatable (media=image+video+sticker)")
    p_search.add_argument("--with-media", dest="with_media", choices=["any", "yes", "no"],
                          default="any", help="filter by whether media file is archived")
    p_search.add_argument("--view", choices=["compact", "full"], default="full",
                          help="row detail in --json output (default full)")
    p_search.add_argument("--include-reactions", action="store_true",
                          help="include reaction rows (excluded by default)")
    mode_group = p_search.add_mutually_exclusive_group()
    mode_group.add_argument("--semantic", action="store_true",
                            help="semantic (embedding) search instead of FTS5")
    mode_group.add_argument("--hybrid", action="store_true",
                            help="hybrid search: FTS5 + semantic rankings merged (RRF)")
    p_search.add_argument("--min-score", type=float, default=None,
                          help="minimum cosine similarity for --semantic/--hybrid")
    p_search.add_argument("--page", type=int, default=1, help="page number (default 1)")
    p_search.add_argument("--page-size", type=int, default=50, help="results per page (max 200)")
    p_search.add_argument("--json", action="store_true", help="output JSON")

    p_chats = sub.add_parser("chats", help="list archived chats (read-only)")
    p_chats.add_argument("--kind", choices=["group", "dm", "channel", "status", "other"],
                         default=None, help="chat kind filter")
    p_chats.add_argument("--json", action="store_true", help="output JSON")

    p_messages = sub.add_parser("messages", help="show a chat's messages (read-only)")
    p_messages.add_argument("chat_id", type=int, help="numeric chat id (see: wparchive chats)")
    p_messages.add_argument("--page", type=int, default=1, help="page number (1=newest page)")
    p_messages.add_argument("--page-size", type=int, default=50, help="messages per page (max 200)")
    p_messages.add_argument("--type", dest="msg_kind", choices=_MSG_KIND_CHOICES,
                            action="append", default=None,
                            help="message kind filter, repeatable (media=image+video+sticker)")
    p_messages.add_argument("--with-media", dest="with_media", choices=["any", "yes", "no"],
                            default="any", help="filter by whether media file is archived")
    p_messages.add_argument("--view", choices=["compact", "full"], default="full",
                            help="row detail in --json output (default full)")
    p_messages.add_argument("--include-reactions", action="store_true",
                            help="include reaction rows (excluded by default)")
    p_messages.add_argument("--json", action="store_true", help="output JSON")

    p_digest = sub.add_parser(
        "digest", help="one-line summaries of messages since a time or cursor (read-only)"
    )
    p_digest.add_argument("--since", default=None,
                          help="lower bound (YYYY-MM-DD = local day, or full ISO)")
    p_digest.add_argument("--until", default=None,
                          help="upper bound (YYYY-MM-DD = local day, or full ISO)")
    p_digest.add_argument("--chat", default=None, help="single chat: id, jid or name")
    p_digest.add_argument("--chats", nargs="*", default=None,
                          help="several chats (ids, jids or names)")
    p_digest.add_argument("--type", dest="msg_kind", choices=_MSG_KIND_CHOICES,
                          action="append", default=None,
                          help="message kind filter, repeatable")
    p_digest.add_argument("--max-chars", type=int, default=4000,
                          help="line budget in characters (default 4000)")
    p_digest.add_argument("--include-reactions", action="store_true",
                          help="include reaction rows (excluded by default)")
    p_digest.add_argument("--since-message-id", default=None,
                          help="cursor: messages strictly after this msg_id (with --chat)")
    p_digest.add_argument("--limit", type=int, default=200, help="maximum messages (max 500)")
    p_digest.add_argument("--json", action="store_true", help="output JSON")

    p_resolve = sub.add_parser(
        "resolve-chat", help="fuzzy-resolve a chat name/jid/id (read-only)"
    )
    p_resolve.add_argument("query", help="chat name (partial/multi-token), jid or id")
    p_resolve.add_argument("--limit", type=int, default=8, help="maximum matches")
    p_resolve.add_argument("--json", action="store_true", help="output JSON")

    p_ask = sub.add_parser(
        "ask", help="ask a natural-language question over the archive (read-only)"
    )
    p_ask.add_argument("question", help="question (Turkish or English)")
    p_ask.add_argument("--chat", default=None, help="chat id, jid or name filter")
    p_ask.add_argument("--sender", default=None, help="sender jid or name filter")
    p_ask.add_argument("--kind", choices=["group", "dm", "channel", "status", "other"],
                       default=None, help="chat kind filter")
    p_ask.add_argument("--type", dest="msg_kind", choices=_MSG_KIND_CHOICES,
                       action="append", default=None,
                       help="message kind filter, repeatable (media=image+video+sticker)")
    p_ask.add_argument("--max-evidence", type=int, default=8,
                       help="evidence citation cap, 1-20 (default 8)")
    p_ask.add_argument("--deleted", choices=["any", "0", "1"], default="any",
                       help="'1' keeps deleted originals eligible (default: excluded)")
    p_ask.add_argument("--json", action="store_true", help="output JSON")

    p_brief = sub.add_parser(
        "briefing",
        help="Turkish daily/weekly briefing (read-only; --save writes the briefings sidecar)",
    )
    p_brief.add_argument("period", nargs="?", choices=["daily", "weekly"],
                         default="daily", help="briefing period (default daily)")
    p_brief.add_argument("--date", default=None, help="anchor date YYYY-MM-DD (default today)")
    p_brief.add_argument("--timezone", default=None, help="IANA timezone override")
    p_brief.add_argument("--save", action="store_true",
                         help="also store the briefing in the briefings sidecar")
    p_brief.add_argument("--json", action="store_true", help="output JSON")

    p_prof = sub.add_parser(
        "profile", help="person/chat/topic profiles and timelines (read-only)"
    )
    prof_sub = p_prof.add_subparsers(dest="profile_action", required=True)
    pp_person = prof_sub.add_parser("person", help="profile of one person")
    pp_person.add_argument("sender", help="person name (full or part) or jid")
    pp_person.add_argument("--limit", type=int, default=50, help="timeline cap (max 200)")
    pp_person.add_argument("--timezone", default=None, help="IANA timezone override")
    pp_person.add_argument("--json", action="store_true", help="output JSON")
    pp_chat = prof_sub.add_parser("chat", help="profile of one chat")
    pp_chat.add_argument("chat", help="chat name, jid or numeric id")
    pp_chat.add_argument("--limit", type=int, default=50, help="timeline cap (max 200)")
    pp_chat.add_argument("--timezone", default=None, help="IANA timezone override")
    pp_chat.add_argument("--json", action="store_true", help="output JSON")
    pp_topic = prof_sub.add_parser("topic", help="chronological topic timeline")
    pp_topic.add_argument("keywords", nargs="+", help="topic words (AND-combined)")
    pp_topic.add_argument("--limit", type=int, default=50, help="timeline cap (max 200)")
    pp_topic.add_argument("--timezone", default=None, help="IANA timezone override")
    pp_topic.add_argument("--chat", default=None, help="narrow to one chat id or exact jid")
    pp_topic.add_argument("--json", action="store_true", help="output JSON")

    p_stats = sub.add_parser("stats", help="show archive statistics (read-only)")
    p_stats.add_argument("--json", action="store_true", help="output JSON")

    p_sem = sub.add_parser(
        "semantic-index", help="build/update the local semantic embedding index"
    )
    p_sem.add_argument("--rebuild", action="store_true", help="drop and rebuild the whole index")
    p_sem.add_argument("--batch-size", type=int, default=None, help="embedding batch size")
    p_sem.add_argument("--json", action="store_true", help="output JSON")
    p_sem.add_argument("--quiet", action="store_true", help="suppress progress/output (for timers)")


    p_ext = sub.add_parser("extract", help="run local OCR/PDF/Whisper extraction into the sidecar index")
    p_ext.add_argument("--limit", type=int, default=None, help="maximum media rows to process")
    p_ext.add_argument("--force", action="store_true", help="reprocess already extracted media")
    p_ext.add_argument("--retry-errors", action="store_true", help="retry failed/skipped rows")
    p_ext.add_argument("--sha", default=None, help="process only one media sha256")
    p_ext.add_argument("--json", action="store_true", help="output JSON")
    p_ext.add_argument("--quiet", action="store_true", help="suppress progress/output")

    p_sm = sub.add_parser("search-media", help="search OCR/PDF/transcript text (read-only)")
    p_sm.add_argument("q", help="words/phrase to find")
    p_sm.add_argument("--page", type=int, default=1)
    p_sm.add_argument("--page-size", type=int, default=50)
    p_sm.add_argument("--json", action="store_true")

    p_tasks = sub.add_parser("tasks", help="extract tasks and manage reminders")
    t_sub = p_tasks.add_subparsers(dest="tasks_action", required=True)
    t_ext = t_sub.add_parser("extract", help="extract tasks from messages")
    t_ext.add_argument("--limit", type=int, default=None)
    t_ext.add_argument("--since", type=int, default=None)
    t_ext.add_argument("--force", action="store_true")
    t_ext.add_argument("--dry-run", action="store_true", dest="dry_run")
    t_ext.add_argument("--json", action="store_true")
    t_list = t_sub.add_parser("list", help="list tasks")
    t_list.add_argument("--status", choices=["pending", "done", "dismissed", "all"], default="pending")
    t_list.add_argument("--search", default=None)
    t_list.add_argument("--limit", type=int, default=100)
    t_list.add_argument("--offset", type=int, default=0)
    t_list.add_argument("--json", action="store_true")
    t_up = t_sub.add_parser("upcoming", help="upcoming pending tasks")
    t_up.add_argument("--days", type=int, default=7)
    t_up.add_argument("--no-overdue", action="store_true")
    t_up.add_argument("--include-undated", action="store_true")
    t_up.add_argument("--json", action="store_true")
    t_due = t_sub.add_parser("due", help="tasks currently due for reminder")
    t_due.add_argument("--window", type=int, default=60)
    t_due.add_argument("--json", action="store_true")
    t_add = t_sub.add_parser("add", help="add a manual task/reminder")
    t_add.add_argument("title")
    t_add.add_argument("--details", default=None)
    t_add.add_argument("--due-date", default=None)
    t_add.add_argument("--due-at", default=None)
    t_add.add_argument("--all-day", action="store_true", default=None)
    t_add.add_argument("--json", action="store_true")
    for act in ("done", "dismiss"):
        tp = t_sub.add_parser(act, help=f"mark a task {act}")
        tp.add_argument("id", type=int)
        tp.add_argument("--json", action="store_true")
    t_stats = t_sub.add_parser("stats", help="task statistics")
    t_stats.add_argument("--json", action="store_true")

    p_mcp = sub.add_parser("mcp", help="run the read-only MCP server (default: stdio)")
    p_mcp.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio",
                       help="MCP transport (default stdio)")
    p_mcp.add_argument("--host", default=None, help="HTTP bind host (streamable-http only)")
    p_mcp.add_argument("--port", type=int, default=None, help="HTTP port (streamable-http only)")

    args = parser.parse_args(argv)
    _setup_logging()
    cfg = load_config(args.config)
    if args.cmd == "run":
        return cmd_run(cfg, show_qr=args.show_qr)
    if args.cmd == "web":
        return cmd_web(cfg, action=args.web_action)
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
    if args.cmd == "doctor":
        return cmd_doctor(cfg, args)
    if args.cmd == "search":
        return cmd_search(cfg, args)
    if args.cmd == "chats":
        return cmd_chats(cfg, args)
    if args.cmd == "messages":
        return cmd_messages(cfg, args)
    if args.cmd == "digest":
        return cmd_digest(cfg, args)
    if args.cmd == "resolve-chat":
        return cmd_resolve_chat(cfg, args)
    if args.cmd == "ask":
        return cmd_ask(cfg, args)
    if args.cmd == "briefing":
        return cmd_briefing(cfg, args)
    if args.cmd == "profile":
        return cmd_profile(cfg, args)
    if args.cmd == "stats":
        return cmd_stats(cfg, args)
    if args.cmd == "semantic-index":
        return cmd_semantic_index(cfg, args)
    if args.cmd == "extract":
        return cmd_extract(cfg, args)
    if args.cmd == "search-media":
        return cmd_search_media(cfg, args)
    if args.cmd == "tasks":
        return cmd_tasks(cfg, args)
    if args.cmd == "mcp":
        return cmd_mcp(cfg, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
