"""Media pipeline: download (worker pool) -> compress -> dedup -> store.

- images: Pillow, RGB, longest side <= 1600px (LANCZOS), WebP q78 method4,
  GPS EXIF stripped, capture date kept.
- videos: ffmpeg 720p max (min(720, ih)), libx264 crf30 preset medium,
  aac 96k, +faststart.
- audio: Opus 24k mono 24 kHz.
- stickers/documents: stored as-is (documents are never recompressed).
- If the compressed result is not smaller than the original, the original is
  kept and compressed=0.
- SHA-256 of the ORIGINAL bytes deduplicates media files.
- History-sync media is skipped by default (skip_history_media): expired CDN
  references only produce empty errors and unnecessary request load.
- Failures never lose the message: the message is stored without media and
  the failure is written to the events table.
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from PIL import Image
from PIL.Image import Exif

from .config import Config
from .normalize import MediaRef, parse_iso
from .store import Store

log = logging.getLogger("wparchive.media")

# Summary log cadence for skipped history-media items (per-skip debug noise
# would be useless; one line per N keeps journald readable).
HISTORY_SKIP_LOG_EVERY = 250

# GPS IFD pointer tag (IFD0) and GPS data tag inside the EXIF sub-IFD
TAG_GPS_POINTER = 0x8825
TAG_EXIF_IFD = 0x8769

MIME_EXT_OVERRIDES = {
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/png": "png",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "audio/ogg; codecs=opus": "opus",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/amr": "amr",
    "audio/aac": "aac",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "text/vcard": "vcf",
    "application/vnd.android.package-archive": "apk",
    "application/zip": "zip",
}


def sha256_of(data: bytes) -> str:
    return sha256(data).hexdigest()


def ext_for_mime(mime: str | None, filename: str | None = None, default: str = "bin") -> str:
    if filename and "." in filename:
        suffix = filename.rsplit(".", 1)[1].lower()
        if 1 <= len(suffix) <= 5:
            return suffix
    if mime:
        mime = mime.split(";")[0].strip().lower()
        if mime in MIME_EXT_OVERRIDES:
            return MIME_EXT_OVERRIDES[mime]
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            return guessed.lstrip(".")
    return default


def _sanitize_exif(im: Image.Image, strip_gps: bool) -> bytes:
    """Return EXIF bytes without GPS data; capture date is preserved."""
    try:
        exif = im.getexif()
        if not exif:
            return b""
        if strip_gps:
            # force-load the EXIF sub-IFD so it is re-serialized on tobytes()
            exif.get_ifd(TAG_EXIF_IFD)
            exif.pop(TAG_GPS_POINTER, None)
        data = exif.tobytes() if isinstance(exif, Exif) else b""
        return data or b""
    except Exception:  # noqa: BLE001 - never fail archiving on EXIF quirks
        return b""


def compress_image(data: bytes, cfg: Config) -> tuple[bytes, str, int, int]:
    """Re-encode a photo as WebP. Returns (bytes, ext, width, height)."""
    with Image.open(io.BytesIO(data)) as im:
        exif_bytes = _sanitize_exif(im, cfg.media.strip_gps)
        im.load()
        width, height = im.size
        if im.mode != "RGB":
            im = im.convert("RGB")
        longest = max(width, height)
        if longest > cfg.media.image_max_side:
            scale = cfg.media.image_max_side / float(longest)
            im = im.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))),
                Image.LANCZOS,
            )
        out = io.BytesIO()
        save_kwargs: dict = {
            "format": "WEBP",
            "quality": cfg.media.image_quality,
            "method": 4,
        }
        if exif_bytes:
            save_kwargs["exif"] = exif_bytes
        im.save(out, **save_kwargs)
        return out.getvalue(), "webp", im.size[0], im.size[1]


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed rc={proc.returncode}: {proc.stderr.decode(errors='replace')[-400:]}"
        )


def ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        return {}
    try:
        return json.loads(proc.stdout.decode())
    except (ValueError, TypeError):
        return {}


def _probe_dims_duration(info: dict) -> tuple[int | None, int | None, float | None]:
    width = height = None
    duration = None
    try:
        duration = float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        pass
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "video" and width is None:
            try:
                width, height = int(stream["width"]), int(stream["height"])
            except (KeyError, TypeError, ValueError):
                pass
        if stream.get("codec_type") == "audio" and duration is None:
            try:
                duration = float(stream.get("duration"))
            except (TypeError, ValueError):
                pass
    return width, height, duration


def compress_video(data: bytes, cfg: Config, tmp_dir: Path) -> tuple[bytes, str, int | None, int | None, float | None]:
    """Re-encode video to <=720p H.264/AAC. Returns (bytes, ext, w, h, duration)."""
    tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    src = Path(tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".src", delete=False).name)
    dst = Path(tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".mp4", delete=False).name)
    try:
        src.write_bytes(data)
        max_h = cfg.media.video_max_height
        _run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src),
                "-vf", f"scale=-2:'min({max_h},ih)'",
                "-c:v", "libx264", "-crf", str(cfg.media.video_crf), "-preset", "medium",
                "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart",
                "-map_metadata", "-1",
                str(dst),
            ]
        )
        out = dst.read_bytes()
        info = ffprobe(dst)
        width, height, duration = _probe_dims_duration(info)
        return out, "mp4", width, height, duration
    finally:
        for p in (src, dst):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def compress_audio(data: bytes, cfg: Config, tmp_dir: Path) -> tuple[bytes, str, float | None]:
    """Re-encode audio as Opus 24 kHz mono at the configured bitrate."""
    tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    src = Path(tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".src", delete=False).name)
    dst = Path(tempfile.NamedTemporaryFile(dir=tmp_dir, suffix=".opus", delete=False).name)
    try:
        src.write_bytes(data)
        _run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src),
                "-vn",
                "-c:a", "libopus", "-b:a", cfg.media.audio_bitrate,
                "-ar", "24000", "-ac", "1",
                "-map_metadata", "-1",
                str(dst),
            ]
        )
        out = dst.read_bytes()
        info = ffprobe(dst)
        _, _, duration = _probe_dims_duration(info)
        return out, "opus", duration
    finally:
        for p in (src, dst):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _is_history_key(is_history: bool) -> str:
    """Pacing-state bucket key: live traffic vs history-sync media."""
    return "history" if is_history else "live"


class MediaProcessor:
    """ThreadPool-based media worker. Downloads via the neonize client are
    serialized with a lock (FFI safety); compression runs in parallel."""

    def __init__(self, cfg: Config, store: Store, logger=None):
        self.cfg = cfg
        self.store = store
        self.log = logger or log
        self._download_lock = threading.Lock()
        self._bucket_lock = threading.Lock()
        self._buckets = {
            "live": [float(cfg.media.max_live_per_minute), time.monotonic()],
            "history": [float(cfg.media.max_history_per_minute), time.monotonic()],
        }
        self._last_call = {"live": 0.0, "history": 0.0}
        self._history_skipped = 0
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, cfg.media.workers), thread_name_prefix="wpmedia"
        )

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def submit(
        self,
        chat_id: int,
        msg_id: str,
        media: MediaRef,
        msg_kind: str,
        raw_bytes: bytes | None = None,
        downloader=None,
        is_history: bool = False,
        sent_at: str | None = None,
    ) -> None:
        """Queue a download/compress job; DB update happens when it finishes."""
        self._executor.submit(
            self._process_safe, chat_id, msg_id, media, msg_kind, raw_bytes,
            downloader, is_history, sent_at,
        )

    # ------------------------------------------------------- history policy
    def _history_media_allowed(self, sent_at: str | None) -> bool:
        """Should media of a history-sync item still be downloaded?

        Default (skip_history_media=true): never — expired CDN references only
        produce empty errors plus request load (RISK-RAPORU.md §5.1). When the
        skip is disabled, only messages younger than
        history_media_max_age_days are attempted; unknown age counts as old.
        """
        if self.cfg.media.skip_history_media:
            return False
        sent = parse_iso(sent_at) if sent_at else None
        if sent is None:
            return False
        age_days = (datetime.now(UTC) - sent).total_seconds() / 86400.0
        return age_days <= max(0, self.cfg.media.history_media_max_age_days)

    def _record_history_skip(self, msg_id: str) -> None:
        self._history_skipped += 1
        n = self._history_skipped
        if n == 1 or n % HISTORY_SKIP_LOG_EVERY == 0:
            self.log.info(
                "history media download skipped msg=%s total=%d (skip_history_media)",
                msg_id, n,
            )

    # ------------------------------------------------------------------ jobs
    def _download(self, downloader, media: MediaRef, is_history: bool = False) -> bytes | None:
        # Rate-limit the actual network call (download_any) so we never burst
        # media requests at WhatsApp servers (ban-risk throttle). Live traffic
        # and history-sync media each use their own spacing + per-minute cap:
        #   1) spacing: at least min_interval_* seconds since the same
        #      class's previous download finished;
        #   2) token bucket: at most max_*_per_minute requests per minute —
        #      the bucket starts full, refills at cap/60 tokens per second
        #      and every request spends one token.
        # Sleeping while holding _bucket_lock is fine: downloads are
        # serialized by _download_lock anyway, and the two throttles for a
        # class must not race.
        key = _is_history_key(is_history)
        interval = (
            self.cfg.media.min_interval_history
            if is_history
            else self.cfg.media.min_interval_live
        )
        cap = int(
            self.cfg.media.max_history_per_minute
            if is_history
            else self.cfg.media.max_live_per_minute
        )
        if cap < 1:
            # cap=0 would block forever (and divide by zero below) — that is
            # a configuration error, not something to wait out silently.
            raise ValueError(
                f"media max_{key}_per_minute={cap} is invalid; "
                "the per-minute download budget needs >= 1"
            )
        with self._bucket_lock:
            # 1) spacing: honor the class's min_interval since its last call
            now = time.monotonic()
            wait = interval - (now - self._last_call[key])
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            # 2) token bucket: credit tokens accrued since the last refill
            tokens, refill_at = self._buckets[key]
            tokens = min(float(cap), tokens + max(0.0, now - refill_at) * cap / 60.0)
            refill_at = now
            if tokens < 1.0:
                # budget spent: block until one token has accrued
                time.sleep((1.0 - tokens) * 60.0 / cap)
                tokens = 1.0
            now = time.monotonic()
            self._buckets[key] = [tokens - 1.0, now]
        with self._download_lock:
            try:
                return self._download_with_timeout(downloader)
            finally:
                # spacing anchor: the moment the previous download returned
                # (set after the call so a slow body cannot eat into the
                # next call's spacing). Atomic float write; readers hold
                # _bucket_lock.
                self._last_call[key] = time.monotonic()

    def _download_with_timeout(self, downloader) -> bytes | None:
        """Run the blocking downloader call under a hard watchdog.

        neonize's download_any has no timeout of its own (the Go side uses
        context.Background() and whatsmeow's HTTP client sets none), so a
        stalled CDN GET could otherwise pin a worker forever. The watchdog
        bounds the wait; an abandoned call keeps running in its daemon thread
        with its result ignored — the message is then stored without media.
        """
        outcome: list[tuple[str, object]] = []
        done = threading.Event()

        def target() -> None:
            try:
                outcome.append(("ok", downloader()))
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                outcome.append(("err", exc))
            finally:
                done.set()

        worker = threading.Thread(target=target, name="wpmedia-dl", daemon=True)
        worker.start()
        if not done.wait(self.cfg.media.download_timeout):
            raise TimeoutError(
                f"media download exceeded {self.cfg.media.download_timeout:.0f}s"
            )
        kind, payload = outcome[0]
        if kind == "err":
            raise payload
        return payload

    def _process_safe(
        self, chat_id, msg_id, media, msg_kind, raw_bytes, downloader,
        is_history=False, sent_at=None,
    ) -> None:
        try:
            self.process_job(
                chat_id, msg_id, media, msg_kind, raw_bytes, downloader,
                is_history=is_history, sent_at=sent_at,
            )
        except Exception as exc:  # noqa: BLE001 - report, never crash the pool
            # Keep the technical error text (driver/library message) for
            # diagnosis; it never contains message content, and jids are
            # masked by the log RedactFilter.
            detail = f"{type(exc).__name__}: {exc}"[:300]
            self.log.warning("media failed chat=%s msg=%s: %s", chat_id, msg_id, detail)
            self.store.add_event(
                "media_error", msg_id=msg_id, summary=type(exc).__name__,
                detail=detail,
            )

    def process_job(
        self,
        chat_id: int,
        msg_id: str,
        media: MediaRef,
        msg_kind: str,
        raw_bytes: bytes | None = None,
        downloader=None,
        is_history: bool = False,
        sent_at: str | None = None,
    ) -> str | None:
        """Full pipeline for one attachment. Returns sha256 or None."""
        # History-sync items: skip the DOWNLOAD when the policy says so
        # (pre-downloaded bytes are always welcome — they cost no request).
        if is_history and raw_bytes is None and not self._history_media_allowed(sent_at):
            self._record_history_skip(msg_id)
            return None
        if raw_bytes is None and downloader is None:
            self.store.add_event(
                "media_error", msg_id=msg_id, summary="no_source"
            )
            return None
        if raw_bytes is None:
            raw_bytes = self._download(downloader, media, is_history=is_history)
            if not raw_bytes:
                raise RuntimeError("empty download")
        digest = sha256_of(raw_bytes)

        existing = self.store.get_media(digest)
        if existing is not None:
            self.store.set_media_sha256(chat_id, msg_id, digest)
            return digest

        ext = ext_for_mime(media.mime, media.filename, default="bin")
        stored = raw_bytes
        stored_ext = ext
        stored_mime = media.mime
        compressed = 0
        width, height, duration = media.width, media.height, media.duration

        if msg_kind == "image":
            # photos -> WebP; stickers (also image/webp) are excluded by kind
            data, stored_ext, width, height = compress_image(raw_bytes, self.cfg)
            stored, stored_mime = data, "image/webp"
            compressed = 1
        elif msg_kind == "video":
            data, stored_ext, width, height, duration = compress_video(
                raw_bytes, self.cfg, self.cfg.storage.tmp_dir
            )
            stored, stored_mime = data, "video/mp4"
            compressed = 1
        elif msg_kind == "audio":
            data, stored_ext, duration = compress_audio(
                raw_bytes, self.cfg, self.cfg.storage.tmp_dir
            )
            stored, stored_mime = data, "audio/ogg"
            compressed = 1
        # stickers and documents (and anything else): kept as-is, compressed=0

        if compressed and len(stored) >= len(raw_bytes):
            # compression did not pay off -> keep the original
            stored, stored_ext, stored_mime, compressed = raw_bytes, ext, media.mime, 0
            width, height, duration = media.width, media.height, media.duration

        path = self._write_media_file(digest, stored_ext, stored)
        self.store.upsert_media(
            {
                "sha256": digest,
                "path": str(path),
                "mime": stored_mime,
                "orig_size": len(raw_bytes),
                "stored_size": len(stored),
                "width": width,
                "height": height,
                "duration": duration,
                "compressed": compressed,
            }
        )
        self.store.set_media_sha256(chat_id, msg_id, digest)
        self.log.info(
            "media stored msg=%s kind=%s compressed=%d %d->%d bytes",
            msg_id, media.mime, compressed, len(raw_bytes), len(stored),
        )
        return digest

    def _write_media_file(self, digest: str, ext: str, data: bytes) -> Path:
        subdir = self.cfg.storage.media_dir / digest[:2]
        subdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = subdir / f"{digest}.{ext}"
        tmp_path = path.with_suffix(path.suffix + ".part")
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        tmp_path.chmod(0o600)
        tmp_path.replace(path)
        return path


def check_tool_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
