"""neonize (whatsmeow) client wiring — READ-ONLY archive bridge.

This module connects the archive to WhatsApp and never issues any write
operation: no messages are sent, no groups are modified, no profile state is
changed. Only event callbacks and media downloads (a read) are used.

Reconnection: exponential backoff 5, 10, 20, 40 ... capped at 300 s.
QR pairing: on first run the QR is written as PNG + base64 to
<mount>/session/ and (optionally) printed to the terminal.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from datetime import UTC, datetime

from neonize.client import NewClient
from neonize.events import (
    ConnectedEv,
    DisconnectedEv,
    GroupInfoEv,
    HistorySyncEv,
    JoinedGroupEv,
    KeepAliveRestoredEv,
    KeepAliveTimeoutEv,
    LoggedOutEv,
    MessageEv,
    OfflineSyncCompletedEv,
    PairStatusEv,
    PushNameEv,
    QREv,
    StreamReplacedEv,
    UndecryptableMessageEv,
)
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import ProtocolMessage
from neonize.utils.jid import Jid2String

from . import normalize as nz
from .config import Config, chat_allowed
from .media import DownloadLimiter, MediaProcessor
from .revoke import handle_deletion
from .namesync import sync_names
from .store import Store, disk_usage_pct

log = logging.getLogger("wparchive.client")

QR_REFRESH_LIMIT = 12  # pairing requests before we stop and warn
QR_CYCLE_MAX_SLEEP = 600

WRAPPER_FIELDS = (
    "ephemeralMessage",
    "viewOnceMessage",
    "viewOnceMessageV2",
    "viewOnceMessageV2Extension",
)


def _present(obj):
    try:
        return obj if obj.ListFields() else None
    except Exception:  # noqa: BLE001
        return None


def _jid_str(j) -> str | None:
    """JID proto or scalar -> 'user@server' (or scalar)."""
    if j is None:
        return None
    if isinstance(j, str):
        return j or None
    try:
        if j.IsEmpty:
            return None
        return Jid2String(j)
    except Exception:  # noqa: BLE001
        return str(j) or None


def _quoted_id(m) -> str | None:
    ctx = getattr(m, "contextInfo", None)
    if ctx is not None and getattr(ctx, "stanzaId", ""):
        return ctx.stanzaId
    return None


def extract_payload(wa):
    """WA Message -> (kind, text, caption, MediaRef|None, quoted_id).

    Unwraps ephemeral/view-once containers; returns kind='other' for
    unsupported payloads (the raw event keeps everything).
    """
    for _ in range(6):
        unwrapped = False
        for field in WRAPPER_FIELDS:
            sub = getattr(wa, field, None)
            if sub is not None and sub.ListFields():
                wa = getattr(sub, "message")
                unwrapped = True
                break
        if not unwrapped:
            break

    if wa.conversation:
        return "text", wa.conversation, None, None, None

    m = _present(wa.extendedTextMessage)
    if m:
        return "text", m.text, None, None, _quoted_id(m)

    m = _present(wa.imageMessage)
    if m:
        ref = nz.MediaRef(
            mime=m.mimetype or "image/jpeg",
            declared_size=int(m.fileLength) if m.fileLength else None,
            width=int(m.width) if m.width else None,
            height=int(m.height) if m.height else None,
        )
        return "image", None, (m.caption or None), ref, _quoted_id(m)

    for field in ("videoMessage", "ptvMessage"):
        m = _present(getattr(wa, field, None))
        if m:
            ref = nz.MediaRef(
                mime=m.mimetype or "video/mp4",
                declared_size=int(m.fileLength) if m.fileLength else None,
                width=int(m.width) if m.width else None,
                height=int(m.height) if m.height else None,
                duration=float(m.seconds) if m.seconds else None,
            )
            return "video", None, (m.caption or None), ref, _quoted_id(m)

    m = _present(wa.audioMessage)
    if m:
        ref = nz.MediaRef(
            mime=m.mimetype or "audio/ogg",
            declared_size=int(m.fileLength) if m.fileLength else None,
            duration=float(m.seconds) if m.seconds else None,
        )
        return "audio", None, None, ref, _quoted_id(m)

    m = _present(wa.documentMessage)
    if m:
        ref = nz.MediaRef(
            mime=m.mimetype or "application/octet-stream",
            filename=m.fileName or None,
            declared_size=int(m.fileLength) if m.fileLength else None,
        )
        return "document", None, (m.caption or None), ref, _quoted_id(m)

    m = _present(getattr(wa, "documentWithCaptionMessage", None))
    if m:
        # `message` is a full Message container here; the actual document
        # fields live under .documentMessage
        d = m.message.documentMessage
        ref = nz.MediaRef(
            mime=d.mimetype or "application/octet-stream",
            filename=d.fileName or None,
            declared_size=int(d.fileLength) if d.fileLength else None,
        )
        return "document", None, (d.caption or None), ref, _quoted_id(d)

    m = _present(wa.stickerMessage)
    if m:
        ref = nz.MediaRef(
            mime=m.mimetype or "image/webp",
            declared_size=int(m.fileLength) if m.fileLength else None,
            width=int(m.width) if m.width else None,
            height=int(m.height) if m.height else None,
        )
        return "sticker", None, None, ref, None

    m = _present(wa.locationMessage) or _present(wa.liveLocationMessage)
    if m:
        # liveLocationMessage has neither `name` nor `address`
        name = getattr(m, "name", None)
        address = getattr(m, "address", None)
        text = " ".join(x for x in (name, address) if x)
        if getattr(m, "degreesLatitude", 0.0) or getattr(m, "degreesLongitude", 0.0):
            text = (text + f" ({m.degreesLatitude:.5f},{m.degreesLongitude:.5f})").strip()
        return "location", text or None, None, None, _quoted_id(m)

    m = _present(wa.contactMessage)
    if m:
        return "contact", m.displayName or None, None, None, _quoted_id(m)

    m = _present(wa.contactsArrayMessage)
    if m:
        names = "; ".join(c.displayName for c in m.contacts if c.displayName)
        return "contact", names or None, None, None, None

    m = _present(wa.reactionMessage)
    if m:
        # ReactionMessage carries the emoji in `text` (there is no `emoji` field)
        return "reaction", m.text or None, None, None, (m.key.ID if m.key.ID else None)

    for field in ("pollCreationMessage", "pollCreationMessageV2", "pollCreationMessageV3"):
        m = _present(getattr(wa, field, None))
        if m:
            return "poll", getattr(m, "name", None), None, None, _quoted_id(m)

    m = _present(getattr(wa, "groupInviteMessage", None))
    if m:
        # fields are groupJID/groupName (there is no `groupNameJid`)
        return "other", (m.groupName or m.caption or None), None, None, None

    return "other", None, None, None, None


class DiskWatch(threading.Thread):
    """Logs a warning when the storage filesystem crosses the threshold,
    plus a once-a-day read-only size summary of the media folder (no cleanup
    is ever performed here)."""

    MEDIA_SIZE_LOG_INTERVAL = 86400.0  # seconds

    def __init__(self, cfg: Config, store: Store, interval: float = 600.0):
        super().__init__(name="wpdiskwatch", daemon=True)
        self.cfg = cfg
        self.store = store
        self.interval = interval
        self._last_event_at = 0.0
        self._last_size_log = 0.0  # 0.0 -> log once right after startup

    def _media_dir_stats(self) -> tuple[int, int]:
        """(total bytes, file count) of the media folder — read-only walk."""
        total = 0
        files = 0
        try:
            for path in self.cfg.storage.media_dir.rglob("*"):
                try:
                    if path.is_file():
                        total += path.stat().st_size
                        files += 1
                except OSError:
                    continue
        except OSError:
            pass
        return total, files

    def run(self) -> None:
        while True:
            try:
                pct = disk_usage_pct(self.cfg.storage.root)
                if pct >= self.cfg.disk_warn_pct:
                    now = time.time()
                    log.warning("storage %.1f%% used (>= %d%%)", pct, self.cfg.disk_warn_pct)
                    if now - self._last_event_at > 3600:
                        self.store.add_event("disk_warning", summary=f"{pct:.1f}% used")
                        self._last_event_at = now
                if time.monotonic() - self._last_size_log >= self.MEDIA_SIZE_LOG_INTERVAL:
                    self._last_size_log = time.monotonic()
                    total, files = self._media_dir_stats()
                    log.info(
                        "media folder: %.1f MiB in %d files (read-only check)",
                        total / 1048576, files,
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("disk watch failed: %s", type(exc).__name__)
            time.sleep(self.interval)


class ArchiveClient:
    """Owns the neonize client lifecycle and the event -> archive pipeline."""

    def __init__(self, cfg: Config, store: Store, show_qr: bool = False):
        self.cfg = cfg
        self.store = store
        self.show_qr = show_qr
        # Shared across reconnects so fresh MediaProcessor instances never
        # reset the live/history download budget or race the download lock.
        self._download_limiter = DownloadLimiter(
            int(cfg.media.max_live_per_minute),
            int(cfg.media.max_history_per_minute),
        )
        self.media = MediaProcessor(cfg, store, limiter=self._download_limiter)
        self.self_jid: str | None = None
        self._stop_requested = False
        self._session_invalid = False
        self._qr_flood = False
        self._qr_count = 0
        self._qr_cycles = 0
        self._connected_at = 0.0

    # -------------------------------------------------------------- lifecycle
    def stop(self) -> None:
        self._stop_requested = True
        self.media.close()

    def run(self) -> None:
        DiskWatch(self.cfg, self.store).start()
        backoff = 5
        while not self._stop_requested:
            # Fresh processor per connection: queued/running jobs still hold
            # the old neonize client closure, so they must not be reused with
            # the new connection. The limiter (pacing state/lock) is shared.
            try:
                self.media.close()
            except Exception:  # noqa: BLE001
                pass
            self.media = MediaProcessor(
                self.cfg, self.store, limiter=self._download_limiter
            )
            client = None
            started = time.monotonic()
            try:
                client = NewClient(str(self.cfg.session_db_path))
                self._wire_events(client)
                client.connect()
                # clean return happens when stop() was requested
                if self._stop_requested:
                    break
                log.info("connection closed, reconnecting")
                self.store.add_event("disconnected", summary="connect returned")
                if self._qr_flood:
                    self._qr_cycles += 1
                    sleep_s = min(QR_CYCLE_MAX_SLEEP, 60 * self._qr_cycles)
                    log.warning(
                        "repeated pairing requests without pairing; "
                        "waiting %ss before the next attempt", sleep_s,
                    )
                    self._qr_flood = False
                    self._qr_count = 0
                    time.sleep(sleep_s)
                    continue
                raise ConnectionError("connect returned unexpectedly")
            except KeyboardInterrupt:
                self._stop_requested = True
                if client is not None:
                    try:
                        client.stop()
                    except Exception:  # noqa: BLE001
                        pass
                break
            except Exception as exc:  # noqa: BLE001
                if client is not None:
                    try:
                        client.stop()
                    except Exception:  # noqa: BLE001
                        pass
                if self._session_invalid:
                    # Ban-risk mitigation: never auto re-pair. Surface the
                    # invalid session and require the user to restore by hand.
                    self._invalidate_session()
                    self._session_invalid = False
                    self._stop_requested = True
                    log.error(
                        "session invalidated by WhatsApp; service stopped. "
                        "Re-pair only after user action (delete/archive session "
                        "after reviewing Bağlı Cihazlar and, if applicable, "
                        "requesting account review from WhatsApp)."
                    )
                    self.store.add_event("logged_out_stop", summary="service stopped; manual re-pair required")
                    continue
                # long-lived connections reset the backoff
                if time.monotonic() - started > 60:
                    backoff = 5
                log.warning(
                    "connection lost (%s); retry in %ss",
                    type(exc).__name__, backoff,
                )
                self.store.add_event(
                    "connection_error", summary=type(exc).__name__
                )
                time.sleep(backoff)
                backoff = min(backoff * 2, 300)
        self.store.add_event("stopped", summary="archive client stopped")
        log.info("archive client stopped")

    def _invalidate_session(self) -> None:
        """Move the invalid session store aside (manual re-pair required)."""
        db = self.cfg.session_db_path
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            src = db.with_name(db.name + suffix)
            if src.exists():
                dst = src.with_name(f"{db.name}{suffix}.invalid-{stamp}")
                try:
                    src.replace(dst)
                except OSError:
                    pass
        self._clear_qr()
        self.self_jid = None
        log.warning("session invalid — session moved aside; manual re-pair required")

    # -------------------------------------------------------------------- QR
    def _on_qr(self, client: NewClient, qr_data: bytes) -> None:
        self._qr_count += 1
        sdir = self.cfg.storage.session_dir
        png_path = sdir / "qr.png"
        b64_path = sdir / "qr.base64"
        try:
            import io as _io

            import qrcode

            qr = qrcode.QRCode(border=1, error_correction=qrcode.constants.ERROR_CORRECT_L)
            qr.add_data(qr_data)
            qr.make(fit=True)
            buf = _io.BytesIO()
            qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
            png_bytes = buf.getvalue()
            png_path.write_bytes(png_bytes)
            png_path.chmod(0o600)
            b64_path.write_text(base64.b64encode(png_bytes).decode(), encoding="ascii")
            b64_path.chmod(0o600)
            if self.show_qr:
                qr.print_ascii(invert=True, out=None)
        except Exception as exc:  # noqa: BLE001
            log.warning("QR rendering failed: %s", type(exc).__name__)
            self.store.add_event("qr_error", summary=type(exc).__name__)
        log.info(
            "QR #%d ready — scan %s (base64: %s)",
            self._qr_count, png_path, b64_path,
        )
        self.store.add_event("qr", summary=f"qr refreshed #{self._qr_count}")
        if self._qr_count >= QR_REFRESH_LIMIT and not self._stop_requested:
            log.warning(
                "%d QR refreshes without pairing — stopping; scan the QR file",
                self._qr_count,
            )
            self.store.add_event("qr_flood", summary="pairing not completed")
            self._qr_flood = True
            try:
                client.stop()
            except Exception:  # noqa: BLE001
                pass

    def _clear_qr(self) -> None:
        sdir = self.cfg.storage.session_dir
        for name in ("qr.png", "qr.base64"):
            try:
                (sdir / name).unlink(missing_ok=True)
            except OSError:
                pass

    # ---------------------------------------------------------------- events
    def _safe(self, fn):
        def wrapper(client, event):
            try:
                fn(client, event)
            except Exception as exc:  # noqa: BLE001 - never kill the stream
                # Full stack + exception message. Frame locals are never
                # rendered by the logging formatter, so message content
                # cannot leak; __main__.RedactFilter masks jids on top.
                log.warning(
                    "handler %s failed: %s: %s",
                    fn.__name__, type(exc).__name__, exc, exc_info=exc,
                )
                self.store.add_event("handler_error", summary=type(exc).__name__)
        wrapper.__name__ = fn.__name__
        return wrapper

    def _wire_events(self, client: NewClient) -> None:
        client.event(MessageEv)(self._safe(self._on_message))
        client.event(HistorySyncEv)(self._safe(self._on_history))
        client.event(ConnectedEv)(self._safe(self._on_connected))
        client.event(DisconnectedEv)(self._safe(self._on_disconnected))
        client.event(LoggedOutEv)(self._safe(self._on_logged_out))
        client.event(PairStatusEv)(self._safe(self._on_pair_status))
        client.event(GroupInfoEv)(self._safe(self._on_group_info))
        client.event(JoinedGroupEv)(self._safe(self._on_joined_group))
        client.event(PushNameEv)(self._safe(self._on_push_name))
        client.event(UndecryptableMessageEv)(self._safe(self._on_undecryptable))
        client.event(QREv)(self._safe(lambda c, e: None))
        client.event(KeepAliveTimeoutEv)(self._safe(self._on_keepalive_timeout))
        client.event(KeepAliveRestoredEv)(self._safe(self._on_keepalive_restored))
        client.event(StreamReplacedEv)(self._safe(self._on_stream_replaced))
        client.event(OfflineSyncCompletedEv)(self._safe(self._on_offline_sync_done))
        client.qr(self._on_qr)

    def _on_connected(self, client: NewClient, ev) -> None:
        self._connected_at = time.monotonic()
        try:
            me = client.get_me()
            self.self_jid = _jid_str(me.JID)
        except Exception:  # noqa: BLE001
            pass
        self._clear_qr()
        self._qr_count = 0
        self._qr_cycles = 0
        log.info("connected (self=%s)", nz.mask_jid(self.self_jid))
        self.store.add_event("connected", summary="stream connected")
        try:
            stats = sync_names(self.store, self.cfg.session_db_path)
            self.store.add_event(
                "name_sync",
                summary=(f"contacts={stats['contacts_updated']} "
                         f"senders={stats['senders_filled']} chats={stats['chats_filled']}"),
            )
        except Exception as exc:  # noqa: BLE001 - never kill the connection
            log.warning("name sync failed: %s", type(exc).__name__)
            self.store.add_event("name_sync_failed", summary=type(exc).__name__)

    def _on_disconnected(self, client: NewClient, ev) -> None:
        log.info("disconnected (status=%s)", getattr(ev, "status", "?"))
        self.store.add_event("disconnected", summary="stream disconnected")

    def _on_logged_out(self, client: NewClient, ev) -> None:
        log.error("logged out — session invalidated, QR re-pairing required")
        self.store.add_event("logged_out", summary="session invalid; QR required")
        self._session_invalid = True
        try:
            client.stop()
        except Exception:  # noqa: BLE001
            pass

    def _on_pair_status(self, client: NewClient, ev) -> None:
        log.info("pair status: platform=%s error=%s", ev.Platform, ev.Error)
        self.store.add_event("pair_status", summary=f"platform={ev.Platform}")

    def _on_group_info(self, client: NewClient, ev) -> None:
        jid = _jid_str(ev.JID)
        if not jid:
            return
        # ev.Name is a GroupName proto wrapper; store its .Name string.
        name = getattr(getattr(ev, "Name", None), "Name", "") or None
        self.store.ensure_chat(jid, name, "group")

    def _on_joined_group(self, client: NewClient, ev) -> None:
        info = getattr(ev, "GroupInfo", None)
        jid = _jid_str(getattr(info, "JID", None))
        if not jid:
            return
        name = getattr(getattr(info, "GroupName", None), "Name", "") or None
        self.store.ensure_chat(jid, name, "group")

    def _on_push_name(self, client: NewClient, ev) -> None:
        jid = _jid_str(ev.JID)
        if not jid:
            return
        # NewPushName is already a str; fall back to Message.Pushname.
        push = (ev.NewPushName or getattr(ev.Message, "Pushname", "") or None)
        phone = jid.split("@", 1)[0] if jid.endswith("@s.whatsapp.net") else None
        self.store.upsert_contact(jid, phone=phone, push_name=push)

    def _on_undecryptable(self, client: NewClient, ev) -> None:
        info = ev.Info
        chat = _jid_str(info.MessageSource.Chat)
        self.store.add_event(
            "undecryptable", chat_jid=chat, msg_id=info.ID,
            summary="could not decrypt message",
        )
        log.info("undecryptable message in chat=%s", nz.mask_jid(chat))

    def _on_keepalive_timeout(self, client: NewClient, ev) -> None:
        log.warning("keepalive timeout (errors=%s)", getattr(ev, "ErrorCount", "?"))
        self.store.add_event("keepalive_timeout")

    def _on_keepalive_restored(self, client: NewClient, ev) -> None:
        log.info("keepalive restored")
        self.store.add_event("keepalive_restored")

    def _on_stream_replaced(self, client: NewClient, ev) -> None:
        log.warning("stream replaced — session opened elsewhere")
        self.store.add_event("stream_replaced")

    def _on_offline_sync_done(self, client: NewClient, ev) -> None:
        log.info("offline sync completed")
        self.store.add_event("offline_sync_completed")

    # -------------------------------------------------------------- messages
    def _on_message(self, client: NewClient, ev) -> None:
        info = ev.Info
        src = info.MessageSource
        chat_jid = _jid_str(src.Chat)
        if not chat_jid or not chat_allowed(chat_jid, self.cfg.chats):
            return
        sender_jid = _jid_str(src.Sender)
        sent_at = nz.iso_from_epoch(info.Timestamp)
        wa = ev.Message

        pm = wa.protocolMessage
        if pm.ListFields() and pm.type == ProtocolMessage.REVOKE:
            self._handle_revoke(chat_jid, sender_jid, pm, sent_at, raw=ev)
            return

        kind, text, caption, media, quoted = extract_payload(wa)

        if pm.ListFields() and pm.type == ProtocolMessage.MESSAGE_EDIT:
            self.store.add_event(
                "message_edit", chat_jid=chat_jid, msg_id=info.ID,
                summary="message edited (original kept)",
            )

        msg = nz.normalize_message(
            {
                "msg_id": info.ID,
                "chat_jid": chat_jid,
                "sender_jid": sender_jid,
                "sender_name": info.Pushname or None,
                "sent_at": sent_at,
                "kind": kind,
                "text": text,
                "caption": caption,
                "media": media.__dict__ if media else None,
                "quoted_msg_id": quoted,
                "raw": {"from_me": src.IsFromMe, "is_group": src.IsGroup,
                        "server_id": info.ServerID or None},
            }
        )
        if not msg:
            self.store.add_event("normalize_error", chat_jid=chat_jid, msg_id=info.ID)
            return
        chat_id = self.store.ensure_chat(chat_jid, None, msg.chat_kind)
        self.store.store_message(msg)
        self._maybe_queue_media(client, chat_id, msg, media, wa)

    def _handle_revoke(self, chat_jid, actor_jid, pm, sent_at, raw) -> None:
        key = pm.key
        target_chat = key.remoteJID or chat_jid
        target_id = key.ID
        if not target_id or not target_chat:
            self.store.add_event("revoke_invalid", chat_jid=chat_jid)
            return
        deletion = nz.normalize_deletion(
            {
                "msg_id": target_id,
                "chat_jid": target_chat,
                "deleted_by": actor_jid,
                "deleted_at": sent_at,
                "raw": {"type": "revoke"},
            }
        )
        if deletion:
            outcome = handle_deletion(self.store, deletion)
            log.info(
                "revocation processed chat=%s outcome=%s",
                nz.mask_jid(target_chat), outcome,
            )

    def _maybe_queue_media(
        self, client: NewClient, chat_id: int, msg: nz.NormalizedMessage, media, wa
    ) -> None:
        if media is None or msg.kind not in ("image", "video", "audio", "sticker", "document"):
            return

        def downloader():
            return client.download_any(wa)

        self.media.submit(chat_id, msg.msg_id, media, msg.kind, downloader=downloader)

    # -------------------------------------------------------------- history
    @staticmethod
    def _is_history_revoke(w) -> bool:
        pm = w.message.protocolMessage
        return bool(pm.ListFields() and pm.type == ProtocolMessage.REVOKE)

    def _on_history(self, client: NewClient, ev) -> None:
        data = ev.Data
        n = 0
        pending: list[tuple[str, str | None, object]] = []
        batch_size = 200

        def flush() -> None:
            nonlocal n, pending
            if pending:
                n += self._flush_history_batch(client, pending)
                pending = []

        for conv in data.conversations:
            chat_jid = conv.ID or None
            if not chat_jid or not chat_allowed(chat_jid, self.cfg.chats):
                continue
            chat_name = conv.name or None
            for item in conv.messages:
                w = item.message
                if not w.HasField("message"):
                    continue
                if self._is_history_revoke(w):
                    # Commit earlier messages first so the revocation sees
                    # them in the right order.
                    flush()
                    try:
                        n += self._handle_history_item(client, chat_jid, chat_name, w)
                    except Exception as exc:  # noqa: BLE001
                        log.warning(
                            "history revoke failed: %s: %s",
                            type(exc).__name__, exc,
                        )
                    continue
                pending.append((chat_jid, chat_name, w))
                if len(pending) >= batch_size:
                    flush()
        flush()
        log.info("history sync chunk processed (%d messages)", n)
        self.store.add_event("history_sync", summary=f"{n} messages stored")

    def _prepare_history_message(
        self, chat_jid: str, chat_name: str | None, w
    ) -> tuple[str, str | None, nz.NormalizedMessage, object, object] | None:
        key = w.key
        msg_id = key.ID
        if not msg_id:
            return None
        item_chat = key.remoteJID or chat_jid
        from_me = bool(key.fromMe)
        sent_at = nz.iso_from_epoch(w.messageTimestamp)
        wa = w.message

        kind, text, caption, media, quoted = extract_payload(wa)
        if w.messageStubType:
            kind = "system"
            text = "; ".join(p for p in w.messageStubParameters if p) or kind

        sender_jid = None
        if from_me:
            sender_jid = self.self_jid or "me@s.whatsapp.net"
        else:
            sender_jid = key.participant or (item_chat if "@" in item_chat else None)

        msg = nz.normalize_message(
            {
                "msg_id": msg_id,
                "chat_jid": item_chat,
                "chat_name": chat_name,
                "sender_jid": sender_jid,
                "sender_name": w.pushName or None,
                "sent_at": sent_at,
                "kind": kind,
                "text": text,
                "caption": caption,
                "media": media.__dict__ if media else None,
                "quoted_msg_id": quoted,
                "is_history": True,
                "raw": {"from_me": from_me, "status": int(w.status or 0)},
            }
        )
        if not msg:
            return None
        return item_chat, chat_name, msg, media, wa

    def _flush_history_batch(
        self, client: NewClient, items: list[tuple[str, str | None, object]]
    ) -> int:
        """Normalize one batch, store it in one transaction, then queue media.

        Media is only submitted after the database commit succeeds; history
        policy in MediaProcessor.submit rejects skipped downloads before they
        ever enter the worker queue.
        """
        if not items:
            return 0
        prepared = []
        for chat_jid, chat_name, w in items:
            try:
                row = self._prepare_history_message(chat_jid, chat_name, w)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "history item failed: %s: %s", type(exc).__name__, exc
                )
                continue
            if row is not None:
                prepared.append(row)
        if not prepared:
            return 0

        chat_ids: dict[str, int | None] = {}
        for item_chat, chat_name, msg, media, _wa in prepared:
            if media is None or msg.kind not in (
                "image", "video", "audio", "sticker", "document"
            ):
                continue
            if item_chat not in chat_ids:
                try:
                    chat_ids[item_chat] = self.store.ensure_chat(
                        item_chat, chat_name, msg.chat_kind
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("history chat ensure failed: %s", type(exc).__name__)
                    chat_ids[item_chat] = None

        ids = self.store.store_messages([row[2] for row in prepared])
        stored = 0
        for (item_chat, chat_name, msg, media, wa), row_id in zip(prepared, ids):
            if not row_id:
                log.warning("history item store failed msg=%s", msg.msg_id)
                continue
            stored += 1
            if media is None or msg.kind not in (
                "image", "video", "audio", "sticker", "document"
            ):
                continue
            chat_id = chat_ids.get(item_chat)
            if chat_id is None:
                try:
                    chat_id = self.store.ensure_chat(item_chat, chat_name, msg.chat_kind)
                except Exception as exc:  # noqa: BLE001
                    log.warning("history chat ensure failed: %s", type(exc).__name__)
                    continue

            def downloader(wa=wa):
                return client.download_any(wa)

            self.media.submit(
                chat_id, msg.msg_id, media, msg.kind,
                downloader=downloader, is_history=True, sent_at=msg.sent_at,
            )
        return stored

    def _handle_history_item(self, client: NewClient, chat_jid, chat_name, w) -> int:
        if self._is_history_revoke(w):
            key = w.key
            if not key.ID:
                return 0
            item_chat = key.remoteJID or chat_jid
            sent_at = nz.iso_from_epoch(w.messageTimestamp)
            actor = key.participant or None
            self._handle_revoke(item_chat, actor, w.message.protocolMessage, sent_at, raw=None)
            return 1
        return self._flush_history_batch(client, [(chat_jid, chat_name, w)])
