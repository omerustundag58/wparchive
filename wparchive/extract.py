"""Local text extraction for archived media: OCR, PDF text, voice transcription.

Everything runs locally with command-line engines — no cloud APIs, no keys:

- images (stored as compressed WebP/JPEG/PNG): ``tesseract`` OCR to stdout,
- PDF documents: ``pdftotext -layout`` for the embedded text layer, with an
  ``pdftoppm`` (page images) + ``tesseract`` OCR fallback for scans, capped at
  ``max_pdf_pages`` pages,
- voice notes / audio: ``ffmpeg`` converts the source to 16 kHz mono 16-bit
  WAV, then the local whisper.cpp CLI (``whisper-cli``) transcribes it,
- videos: the audio track is extracted with ``ffmpeg -vn`` into the same kind
  of 16 kHz mono WAV and transcribed with whisper.cpp; a video without an
  audio track becomes an ``error`` row with a clear message (never a crash).

Results live in a sidecar SQLite database (``<root>/extract/text.sqlite``) that
is fully rebuildable; the main archive DB is only ever opened READ-ONLY, and
nothing here writes to it. Journal settings mirror the semantic index
(``journal_mode=DELETE``, ``synchronous=NORMAL``, ``busy_timeout``) so parallel
runs block politely instead of corrupting anything; WAL is not required.

Deployment note: this module is optional and degrades to ``error``/``skipped``
rows when engines are missing. A typical Linux box needs ``tesseract``,
``poppler-utils`` (pdftotext/pdftoppm), ``ffmpeg`` and a whisper.cpp build
plus a GGML model (default ``~/.local/share/wparchive/models/ggml-base.bin``).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .normalize import utcnow_iso

log = logging.getLogger("wparchive.extract")

__all__ = [
    "ExtractConfig",
    "ExtractionError",
    "extract_db_path",
    "extract_media",
    "extracted_text",
    "extraction_status",
    "kind_for_mime",
    "list_extractions",
    "run_extraction",
    "text_for_message",
]


class ExtractionError(RuntimeError):
    """One media item could not be extracted (missing binary/model, timeout, ...)."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ExtractConfig:
    """Configuration for the local extraction engines.

    Binary resolution is injectable: a value containing a path separator is
    used verbatim (it must exist as a file), anything else is looked up in
    ``PATH``. Each binary can also be overridden through the environment
    (``WPARCHIVE_TESSERACT``, ``WPARCHIVE_PDFTOTEXT``, ``WPARCHIVE_PDFTOPPM``,
    ``WPARCHIVE_FFMPEG``, ``WPARCHIVE_WHISPER_CLI``), which is handy for
    deployments and lets tests point at fake CLI scripts.

    Attributes:
        enabled: Master switch; ``run_extraction`` becomes a no-op when False.
        tesseract: tesseract binary (images and PDF OCR fallback).
        ocr_langs: tesseract ``-l`` value, e.g. ``"tur+eng"``.
        tessdata_prefix: optional ``TESSDATA_PREFIX`` env for tesseract.
        pdftotext: poppler pdftotext binary (embedded PDF text).
        pdftoppm: poppler pdftoppm binary (renders PDF pages for OCR).
        ffmpeg: ffmpeg binary (audio/video conversion to 16 kHz mono WAV).
        whisper_cli: whisper.cpp command-line binary.
        whisper_model: path of the local GGML model file (``~`` expanded).
        whisper_lang: whisper ``-l`` language code (default Turkish).
        max_chars: stored text is truncated to this many chars (0 disables).
        timeout: per engine command timeout in seconds (<= 0 disables it).
        max_pdf_pages: maximum PDF pages rendered+OCRed in the fallback.
        pdf_min_chars: embedded text shorter than this triggers the OCR
            fallback.
    """

    enabled: bool = True
    tesseract: str = "tesseract"
    ocr_langs: str = "tur+eng"
    tessdata_prefix: str = ""
    pdftotext: str = "pdftotext"
    pdftoppm: str = "pdftoppm"
    ffmpeg: str = "ffmpeg"
    whisper_cli: str = "whisper-cli"
    whisper_model: str = "~/.local/share/wparchive/models/ggml-base.bin"
    whisper_lang: str = "tr"
    max_chars: int = 20000
    timeout: float = 300.0
    max_pdf_pages: int = 10
    pdf_min_chars: int = 20

    _STR_KEYS = (
        "tesseract", "ocr_langs", "tessdata_prefix", "pdftotext", "pdftoppm",
        "ffmpeg", "whisper_cli", "whisper_model", "whisper_lang",
    )
    _INT_KEYS = ("max_chars", "max_pdf_pages", "pdf_min_chars")
    _FLOAT_KEYS = ("timeout",)
    _BOOL_KEYS = ("enabled",)

    @classmethod
    def from_mapping(cls, data: dict, base: "ExtractConfig | None" = None) -> "ExtractConfig":
        """Build a config from a plain mapping.

        Accepts either a flat dict whose keys match the attribute names above
        (unknown keys are ignored) or a dict containing an ``[extract]``
        section, e.g. a full config.toml dump. Missing keys fall back to
        ``base`` (another ExtractConfig, useful for layering) or the class
        defaults. Values are coerced (str/int/float/bool).
        """
        section: dict = data if isinstance(data, dict) else {}
        if isinstance(section.get("extract"), dict):
            section = section["extract"]
        src = base if isinstance(base, ExtractConfig) else cls()
        values: dict = {}
        for key in cls._STR_KEYS:
            if key in section:
                values[key] = str(section[key])
        for key in cls._INT_KEYS:
            if key in section:
                values[key] = int(section[key])
        for key in cls._FLOAT_KEYS:
            if key in section:
                values[key] = float(section[key])
        for key in cls._BOOL_KEYS:
            if key in section:
                values[key] = bool(section[key])
        return replace(src, **values)


# ---------------------------------------------------------------------------
# Sidecar database (own schema; main archive DB is never written)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS extractions(
    sha256 TEXT PRIMARY KEY,
    kind TEXT,
    engine TEXT,
    lang TEXT,
    text TEXT NOT NULL DEFAULT '',
    chars INTEGER,
    status TEXT CHECK(status IN ('ok','empty','error','skipped')),
    error TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_extractions_kind ON extractions(kind);
CREATE INDEX IF NOT EXISTS idx_extractions_status ON extractions(status);
"""

_ROW_COLUMNS = (
    "sha256, kind, engine, lang, text, chars, status, error, updated_at"
)


def extract_db_path(root: str | Path) -> Path:
    """Sidecar DB location ``<root>/extract/text.sqlite`` (no dirs created)."""
    return Path(root) / "extract" / "text.sqlite"


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Open an existing SQLite file read-only; never creates anything."""
    uri = "file:" + urllib.parse.quote(str(Path(path).resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _connect_rw(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the sidecar DB with private permissions."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    if path.exists():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    else:
        try:  # pre-create with 600 so sqlite never widens the permissions
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(_SCHEMA)
    conn.commit()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return conn


def _load_existing(extract_db_path: str | Path) -> dict[str, dict]:
    """Existing sidecar rows by sha256 ({} when the DB is absent/broken)."""
    path = Path(extract_db_path)
    if not path.is_file():
        return {}
    try:
        conn = _connect_ro(path)
    except sqlite3.Error:
        return {}
    try:
        try:
            rows = conn.execute(
                "SELECT sha256, status, updated_at FROM extractions"
            ).fetchall()
        except sqlite3.Error:
            return {}
        return {str(r["sha256"]): dict(r) for r in rows}
    finally:
        conn.close()


def _save_extraction(conn: sqlite3.Connection, *, sha: str, kind: str,
                     engine: str, lang: str, text: str, status: str,
                     error: str, ts: str) -> None:
    with conn:
        conn.execute(
            f"""INSERT INTO extractions({_ROW_COLUMNS})
                VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(sha256) DO UPDATE SET
                  kind = excluded.kind, engine = excluded.engine,
                  lang = excluded.lang, text = excluded.text,
                  chars = excluded.chars, status = excluded.status,
                  error = excluded.error, updated_at = excluded.updated_at""",
            (sha, kind, engine, lang, text, len(text), status, error, ts),
        )


# ---------------------------------------------------------------------------
# Main DB access (READ-ONLY) and path resolution
# ---------------------------------------------------------------------------


def kind_for_mime(mime: str | None) -> str | None:
    """Map a media mime type to an extraction kind (image/pdf/audio/video/None)."""
    m = (mime or "").strip().lower()
    if m.startswith("image/"):
        return "image"
    if m.startswith("audio/"):
        return "audio"
    if m.startswith("video/"):
        return "video"
    if "pdf" in m:  # application/pdf and friends
        return "pdf"
    return None


def _select_media_rows(main_db_path: Path, shas: set[str] | None,
                       limit: int | None) -> list[dict]:
    """Media rows eligible for extraction, from the main DB opened read-only."""
    conn = _connect_ro(main_db_path)
    try:
        try:
            cur = conn.execute(
                "SELECT sha256, path, mime, orig_size, stored_size, width, "
                "height, duration, compressed FROM media "
                "WHERE lower(COALESCE(mime, '')) LIKE 'image/%' "
                "   OR lower(COALESCE(mime, '')) LIKE 'audio/%' "
                "   OR lower(COALESCE(mime, '')) LIKE 'video/%' "
                "   OR lower(COALESCE(mime, '')) LIKE '%pdf%' "
                "ORDER BY sha256"
            )
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"main archive database has no media table: {main_db_path} ({exc})"
            ) from exc
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    if shas is not None:  # unknown shas are simply not in the main DB: ignored
        rows = [r for r in rows if str(r["sha256"]).strip().lower() in shas]
    if limit is not None and limit >= 0:
        rows = rows[:limit]
    return rows


def _media_resolver(storage) -> Callable[[str | Path], Path]:
    """Accept a StorageConfig-like object or a bare root path.

    Mirrors StorageConfig.resolve_media_path: relative stored paths are taken
    relative to the root; missing absolute paths fall back to the same
    ``media/...`` tail under the root's media directory.
    """
    if storage is None:
        raise ValueError(
            "storage is required: pass a StorageConfig-like object "
            "(with resolve_media_path) or the storage root path"
        )
    if hasattr(storage, "resolve_media_path"):
        return storage.resolve_media_path
    root = Path(storage)

    def resolve(stored: str | Path) -> Path:
        path = Path(stored)
        if not path.is_absolute():
            path = root / path
        if path.is_file():
            return path
        parts = path.parts
        if "media" in parts:
            idx = len(parts) - 1 - parts[::-1].index("media")
            tail = parts[idx + 1:]
            if tail:
                candidate = root.joinpath("media", *tail)
                if candidate.is_file():
                    return candidate
        return path

    return resolve


# ---------------------------------------------------------------------------
# Engine plumbing
# ---------------------------------------------------------------------------


def _tail(text: str, n: int = 300) -> str:
    return " ".join((text or "").split())[-n:]


def _exit_error(engine: str, rc: int, stderr: str, stdout: str = "") -> str:
    detail = _tail(stderr) or _tail(stdout)
    msg = f"{engine} exited with code {rc}"
    return f"{msg}: {detail}" if detail else msg


def _run(cmd: list[str], cfg: ExtractConfig, env: dict | None) -> tuple[int, str, str]:
    """Run one engine command; raise ExtractionError on timeout/start failure."""
    timeout = float(cfg.timeout) if cfg.timeout and float(cfg.timeout) > 0 else None
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, env=env, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise ExtractionError(
            f"{Path(cmd[0]).name} timed out after {timeout:g}s"
        ) from None
    except OSError as exc:
        _kill_tree(proc)
        raise ExtractionError(f"{Path(cmd[0]).name} failed to run: {exc}") from exc
    return proc.returncode, out or "", err or ""


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the whole process group (engines may spawn helper processes)."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _resolve_binary(key: str, configured: str) -> str:
    """Resolve an engine binary (env override > configured > PATH lookup)."""
    candidate = (
        os.environ.get(f"WPARCHIVE_{key.upper()}", "").strip()
        or str(configured or "").strip()
        or key
    )
    candidate = os.path.expanduser(candidate)
    if os.sep in candidate or (os.altsep and os.altsep in candidate):
        if os.path.isfile(candidate):
            return candidate
        raise ExtractionError(
            f"{key} binary not found: {candidate}; fix [extract] {key} in config"
        )
    found = shutil.which(candidate)
    if not found:
        raise ExtractionError(
            f"{key} binary {candidate!r} not found in PATH; set [extract] {key} "
            f"or the WPARCHIVE_{key.upper()} environment variable"
        )
    return found


def _subprocess_env(cfg: ExtractConfig) -> dict:
    env = os.environ.copy()
    prefix = str(cfg.tessdata_prefix or "").strip()
    if prefix:
        env["TESSDATA_PREFIX"] = str(Path(prefix).expanduser())
    return env


def _clean_text(text: str, cfg: ExtractConfig) -> str:
    text = (text or "").replace("\x00", " ").strip()
    if cfg.max_chars and cfg.max_chars > 0 and len(text) > cfg.max_chars:
        text = text[: cfg.max_chars]
    return text


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------


def _is_webp(path: Path) -> bool:
    """True when the file has a RIFF/WEBP header (regardless of extension)."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(12)
    except OSError:
        return False
    return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"


def _webp_to_png(path: Path, dest: Path) -> None:
    """Convert WebP to PNG for tesseract builds whose leptonica lacks WebP."""
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001 - optional dependency failure
        raise ExtractionError(f"WebP OCR needs Pillow: {exc}") from exc
    try:
        with Image.open(path) as img:
            if img.mode == "RGBA" or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                canvas.paste(rgba, mask=rgba.split()[-1])
                out_img = canvas
            else:
                out_img = img.convert("RGB")
            out_img.save(dest, format="PNG")
    except Exception as exc:  # noqa: BLE001 - corrupt image
        raise ExtractionError(f"could not convert WebP for OCR: {exc}") from exc


def _extract_image(path: Path, cfg: ExtractConfig, env: dict) -> tuple[str, str, str]:
    """OCR one image file with tesseract; returns (engine, lang, text)."""
    binary = _resolve_binary("tesseract", cfg.tesseract)
    if _is_webp(path):
        # The archive stores photos as WebP; some tesseract/leptonica builds
        # (including the portable MacBook bundle) cannot decode WebP directly.
        with tempfile.TemporaryDirectory(prefix="wparchive-extract-") as tmp:
            png = Path(tmp) / "image.png"
            _webp_to_png(path, png)
            rc, out, err = _run(
                [binary, str(png), "stdout", "-l", cfg.ocr_langs], cfg, env
            )
            if rc != 0:
                raise ExtractionError(_exit_error("tesseract", rc, err, out))
        return "tesseract", cfg.ocr_langs, out
    rc, out, err = _run([binary, str(path), "stdout", "-l", cfg.ocr_langs], cfg, env)
    if rc != 0:
        raise ExtractionError(_exit_error("tesseract", rc, err, out))
    return "tesseract", cfg.ocr_langs, out


def _page_order(page: Path) -> tuple[int, str]:
    m = re.search(r"(\d+)\s*$", page.stem)
    return (int(m.group(1)) if m else 1 << 30, page.name)


def _extract_pdf(path: Path, cfg: ExtractConfig, env: dict) -> tuple[str, str, str]:
    """PDF text: embedded layer via pdftotext, OCR fallback for scans."""
    text = ""
    pdftotext = _resolve_binary("pdftotext", cfg.pdftotext)
    rc, out, err = _run([pdftotext, "-layout", str(path), "-"], cfg, env)
    if rc == 0:
        text = (out or "").strip()
    if len(text) >= max(1, int(cfg.pdf_min_chars)):
        return "pdftotext", "", text
    # Too little embedded text (or pdftotext failed): render + OCR pages.
    try:
        pdftoppm = _resolve_binary("pdftoppm", cfg.pdftoppm)
        tesseract = _resolve_binary("tesseract", cfg.tesseract)
    except ExtractionError as exc:
        raise ExtractionError(
            f"pdf embedded text too short ({len(text)} chars, min "
            f"{cfg.pdf_min_chars}) and OCR fallback unavailable: {exc}"
        ) from exc
    pages = max(1, int(cfg.max_pdf_pages))
    with tempfile.TemporaryDirectory(prefix="wparchive-extract-") as tmp:
        tmp_dir = Path(tmp)
        rc, out, err = _run(
            [pdftoppm, "-png", "-r", "200", "-f", "1", "-l", str(pages),
             str(path), str(tmp_dir / "page")],
            cfg, env,
        )
        if rc != 0:
            raise ExtractionError(_exit_error("pdftoppm", rc, err, out))
        page_files = sorted(tmp_dir.glob("page-*.png"), key=_page_order)
        if not page_files:
            raise ExtractionError("pdftoppm produced no page images")
        page_texts: list[str] = []
        for page in page_files:
            rc, out, err = _run(
                [tesseract, str(page), "stdout", "-l", cfg.ocr_langs], cfg, env
            )
            if rc != 0:
                raise ExtractionError(
                    _exit_error(f"tesseract ({page.name})", rc, err, out)
                )
            page_texts.append((out or "").strip())
    combined = "\n\n".join(t for t in page_texts if t).strip()
    return "pdftoppm+tesseract", cfg.ocr_langs, combined


_FFMPEG_WAV_ARGS = ("-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le")


def _whisper_transcribe(path: Path, cfg: ExtractConfig, env: dict, *,
                        ffmpeg_args: tuple[str, ...] = _FFMPEG_WAV_ARGS,
                        ffmpeg_label: str = "ffmpeg") -> tuple[str, str, str]:
    """ffmpeg-convert *path* to 16 kHz mono WAV, then whisper.cpp transcript.

    Shared by the audio and video engines; ``ffmpeg_args`` selects what is
    converted (the whole audio stream vs. the video's audio track). Returns
    ``(engine, lang, text)``; raises ExtractionError on any failure.
    """
    model = Path(cfg.whisper_model).expanduser()
    if not model.is_file():
        raise ExtractionError(
            f"whisper model not found: {model}; set [extract] whisper_model "
            "to a local whisper.cpp GGML model file"
        )
    whisper = _resolve_binary("whisper_cli", cfg.whisper_cli)
    ffmpeg = _resolve_binary("ffmpeg", cfg.ffmpeg)
    with tempfile.TemporaryDirectory(prefix="wparchive-extract-") as tmp:
        tmp_dir = Path(tmp)
        wav = tmp_dir / "audio.wav"
        rc, out, err = _run(
            [ffmpeg, "-y", "-i", str(path), *ffmpeg_args, str(wav)],
            cfg, env,
        )
        if rc != 0 or not wav.is_file():
            raise ExtractionError(_exit_error(ffmpeg_label, rc, err, out))
        prefix = tmp_dir / "transcript"
        rc, out, err = _run(
            [whisper, "-m", str(model), "-f", str(wav), "-l", cfg.whisper_lang,
             "-otxt", "-of", str(prefix), "-nt"],
            cfg, env,
        )
        if rc != 0:
            raise ExtractionError(_exit_error("whisper-cli", rc, err, out))
        txt_file = Path(str(prefix) + ".txt")
        if not txt_file.is_file():
            raise ExtractionError("whisper-cli produced no transcript file")
        text = txt_file.read_text(encoding="utf-8", errors="replace")
    return "whisper", cfg.whisper_lang, text


def _extract_audio(path: Path, cfg: ExtractConfig, env: dict) -> tuple[str, str, str]:
    """Voice/audio: ffmpeg -> 16 kHz mono WAV -> whisper.cpp transcript."""
    return _whisper_transcribe(path, cfg, env)


def _extract_video(path: Path, cfg: ExtractConfig, env: dict) -> tuple[str, str, str]:
    """Video: extract the audio track (``ffmpeg -vn``) -> whisper transcript.

    A video without an audio track makes ffmpeg fail; that surfaces as an
    ``error`` row carrying ffmpeg's message while the run keeps going. A
    silent video simply yields an ``empty`` transcript like silent audio.
    """
    return _whisper_transcribe(
        path, cfg, env,
        ffmpeg_args=("-vn",) + _FFMPEG_WAV_ARGS,
        ffmpeg_label="ffmpeg (video audio track)",
    )


_EXTRACTORS = {
    "image": _extract_image,
    "pdf": _extract_pdf,
    "audio": _extract_audio,
    "video": _extract_video,
}


# ---------------------------------------------------------------------------
# Batch extraction run
# ---------------------------------------------------------------------------


def run_extraction(*, main_db_path: str | Path,
                   storage,
                   extract_db_path: str | Path,
                   config: ExtractConfig | None = None,
                   limit: int | None = None,
                   force: bool = False,
                   retry_errors: bool = False,
                   shas: list[str] | set[str] | None = None,
                   progress: Callable[[int, int], None] | None = None,
                   now: str | None = None) -> dict:
    """Extract text for eligible media rows into the sidecar DB.

    Only NEW files and the sidecar DB are written; the main archive DB is
    opened read-only and never modified.

    Args:
        main_db_path: path of the main archive SQLite DB.
        storage: StorageConfig-like object (has ``resolve_media_path``) or a
            plain root path used to locate stored media files.
        extract_db_path: sidecar DB path (see ``extract_db_path``).
        config: ExtractConfig (defaults when omitted).
        limit: process at most this many candidate rows.
        force: re-extract even when a valid ``ok``/``empty`` row exists.
        retry_errors: also retry rows whose previous status was ``error`` or
            ``skipped`` (``ok``/``empty`` still need ``force``).
        shas: optional whitelist of media sha256 values; shas unknown to the
            main DB are ignored.
        progress: optional callback ``progress(done, total)`` after each row.
        now: override the ``updated_at`` timestamp (ISO string) for testing.

    Returns a stats dict: ``scanned`` (candidates selected), ``processed``
    (extraction attempted), ``ok``/``empty``/``errors`` (by outcome),
    ``skipped`` (already covered by an existing row), ``missing`` (rows stored
    with status ``skipped``, e.g. media file absent), ``kinds`` (processed
    count per kind), ``elapsed`` seconds. ``scanned`` equals
    ok+empty+errors+missing+skipped.
    """
    cfg = config if config is not None else ExtractConfig()
    started = time.monotonic()
    stats: dict = {
        "scanned": 0, "processed": 0, "ok": 0, "empty": 0, "errors": 0,
        "skipped": 0, "missing": 0, "kinds": {}, "elapsed": 0.0,
    }
    if not cfg.enabled:
        stats["disabled"] = True
        return stats
    main_path = Path(main_db_path)
    if not main_path.is_file():
        raise FileNotFoundError(f"main archive database not found: {main_path}")
    sidecar = Path(extract_db_path)
    wanted = None
    if shas:
        wanted = {str(s).strip().lower() for s in shas if str(s).strip()}
    rows = _select_media_rows(main_path, wanted, limit)
    stats["scanned"] = len(rows)
    if not rows:
        stats["elapsed"] = round(time.monotonic() - started, 3)
        return stats
    existing = _load_existing(sidecar)
    resolver = _media_resolver(storage)
    env = _subprocess_env(cfg)
    ts = now or utcnow_iso()
    conn: sqlite3.Connection | None = None
    total = len(rows)
    try:
        for index, row in enumerate(rows):
            sha = str(row["sha256"])
            kind = kind_for_mime(row["mime"]) or ""
            prev = existing.get(sha)
            if prev is not None and not force:
                prev_status = str(prev.get("status") or "")
                retriable = prev_status in ("error", "skipped")
                if prev_status in ("ok", "empty") or not (retry_errors and retriable):
                    stats["skipped"] += 1
                    if progress:
                        progress(index + 1, total)
                    continue
            try:
                media_path = resolver(row["path"])
                if not media_path.is_file():
                    result = ("skipped", "", "", "", f"media file missing: {row['path']}")
                elif kind not in _EXTRACTORS:
                    result = ("skipped", "", "", "", f"unsupported mime: {row['mime']}")
                else:
                    engine, lang, text = _EXTRACTORS[kind](media_path, cfg, env)
                    text = _clean_text(text, cfg)
                    result = ("ok" if text else "empty", engine, lang, text, "")
            except ExtractionError as exc:
                result = ("error", "", "", "", str(exc))
            except Exception as exc:  # noqa: BLE001 — never abort the whole run
                log.exception("unexpected extraction failure for %s", sha)
                result = ("error", "", "", "", f"{type(exc).__name__}: {exc}")
            status, engine, lang, text, error = result
            if conn is None:  # create/open the sidecar lazily, on first write
                conn = _connect_rw(sidecar)
            _save_extraction(conn, sha=sha, kind=kind, engine=engine, lang=lang,
                             text=text, status=status, error=error, ts=ts)
            stats["processed"] += 1
            if kind:
                stats["kinds"][kind] = stats["kinds"].get(kind, 0) + 1
            if status == "ok":
                stats["ok"] += 1
            elif status == "empty":
                stats["empty"] += 1
            elif status == "error":
                stats["errors"] += 1
            else:  # status == "skipped": media file/mime problem
                stats["missing"] += 1
            if progress:
                progress(index + 1, total)
    finally:
        if conn is not None:
            conn.close()
    stats["elapsed"] = round(time.monotonic() - started, 3)
    log.info(
        "extraction run: scanned=%d processed=%d ok=%d empty=%d errors=%d "
        "skipped=%d missing=%d",
        stats["scanned"], stats["processed"], stats["ok"], stats["empty"],
        stats["errors"], stats["skipped"], stats["missing"],
    )
    return stats


def extract_media(*, main_db_path: str | Path, storage,
                  extract_db_path: str | Path,
                  config: ExtractConfig | None = None, **kwargs) -> dict:
    """Alias for :func:`run_extraction` (same parameters)."""
    return run_extraction(
        main_db_path=main_db_path, storage=storage,
        extract_db_path=extract_db_path, config=config, **kwargs,
    )


# ---------------------------------------------------------------------------
# Read-only helpers (never create files)
# ---------------------------------------------------------------------------


def extracted_text(extract_db_path: str | Path, sha256: str) -> dict | None:
    """Full extraction row for one media sha256, or None (also when no DB)."""
    path = Path(extract_db_path)
    if not path.is_file():
        return None
    conn = _connect_ro(path)
    try:
        row = conn.execute(
            f"SELECT {_ROW_COLUMNS} FROM extractions WHERE sha256 = ?",
            (str(sha256),),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else None


def text_for_message(extract_db_path: str | Path, media_sha256: str) -> dict | None:
    """Extraction row usable for search (status ok/empty) or None.

    Thin helper for wiring extracted text into message search/hybrid/semantic
    ranking: look the message's ``media_sha256`` up here and index ``row["text"]``.
    """
    row = extracted_text(extract_db_path, media_sha256)
    if row is not None and row.get("status") in ("ok", "empty"):
        return row
    return None


def extraction_status(extract_db_path: str | Path) -> dict:
    """Read-only aggregate status of the sidecar DB (never creates files)."""
    path = Path(extract_db_path)
    info: dict = {
        "path": str(path),
        "built": False,
        "count": 0,
        "ok": 0,
        "empty": 0,
        "error": 0,
        "skipped": 0,
        "total_chars": 0,
        "by_kind": {},
        "updated_at": None,
    }
    if not path.is_file():
        return info
    conn = _connect_ro(path)
    try:
        info["count"] = int(conn.execute("SELECT COUNT(*) FROM extractions").fetchone()[0])
        info["total_chars"] = int(
            conn.execute("SELECT COALESCE(SUM(chars), 0) FROM extractions").fetchone()[0]
        )
        info["updated_at"] = conn.execute(
            "SELECT MAX(updated_at) FROM extractions"
        ).fetchone()[0]
        for row in conn.execute(
            "SELECT status, COUNT(*) FROM extractions GROUP BY status"
        ):
            key = str(row[0] or "")
            if key in ("ok", "empty", "error", "skipped"):
                info[key] = int(row[1])
        for row in conn.execute(
            "SELECT COALESCE(kind, 'unknown') AS k, COUNT(*), "
            "COALESCE(SUM(chars), 0) FROM extractions GROUP BY kind"
        ):
            info["by_kind"][str(row[0])] = {"count": int(row[1]), "chars": int(row[2])}
    finally:
        conn.close()
    info["built"] = info["count"] > 0
    return info


def list_extractions(extract_db_path: str | Path, *, status: str | None = None,
                     kind: str | None = None, limit: int | None = None,
                     include_text: bool = False) -> list[dict]:
    """List extraction rows (metadata only unless ``include_text``), read-only."""
    path = Path(extract_db_path)
    if not path.is_file():
        return []
    columns = _ROW_COLUMNS if include_text else (
        "sha256, kind, engine, lang, chars, status, error, updated_at"
    )
    sql = f"SELECT {columns} FROM extractions"
    params: list = []
    wheres: list[str] = []
    if status:
        wheres.append("status = ?")
        params.append(str(status))
    if kind:
        wheres.append("kind = ?")
        params.append(str(kind))
    if wheres:
        sql += " WHERE " + " AND ".join(wheres)
    sql += " ORDER BY updated_at DESC, sha256"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    conn = _connect_ro(path)
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
