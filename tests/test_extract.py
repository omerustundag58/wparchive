"""Tests for wparchive.extract — local OCR / PDF text / whisper transcription.

All engines are fake executable shell scripts, so the tests run offline and
fast while still exercising the real invocation/parsing/cleanup code paths.
"""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from wparchive.config import StorageConfig
from wparchive.extract import (
    ExtractConfig,
    extract_db_path,
    extract_media,
    extracted_text,
    extraction_status,
    kind_for_mime,
    list_extractions,
    run_extraction,
    text_for_message,
)

MAIN_MEDIA_SCHEMA = """
CREATE TABLE IF NOT EXISTS media(
    sha256 TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    mime TEXT,
    orig_size INTEGER,
    stored_size INTEGER,
    width INTEGER,
    height INTEGER,
    duration REAL,
    compressed INTEGER NOT NULL DEFAULT 0
);
"""

# Shared POSIX-sh prelude: appends "name arg1 arg2 ..." lines to $FAKE_LOG.
PRELUDE = """
log_line() {
    name="$1"; shift
    line="$name"
    for a in "$@"; do
        line="$line $a"
    done
    printf '%s\\n' "$line" >> "$FAKE_LOG"
}
"""

SCRIPT_BODIES = {
    "tesseract": """
log_line tesseract "$@"
printf 'TP=%s\\n' "$TESSDATA_PREFIX" >> "$FAKE_LOG"
if [ -f "$1" ] && grep -q EMPTYOCR "$1" 2>/dev/null; then
    exit 0
fi
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
if [ "$FAKE_TESSERACT_MODE" = "error" ]; then
    echo "tesseract boom" >&2
    exit 2
fi
if [ "$FAKE_TESSERACT_MODE" = "empty" ]; then
    exit 0
fi
printf '%s\\n' "${FAKE_TESSERACT_TEXT:-FAKE OCR TEXT}"
""",
    "pdftotext": """
log_line pdftotext "$@"
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
if [ "$FAKE_PDFTOTEXT_MODE" = "error" ]; then
    echo "pdftotext boom" >&2
    exit 3
fi
if [ "$FAKE_PDFTOTEXT_MODE" = "empty" ]; then
    exit 0
fi
printf '%s' "${FAKE_PDFTOTEXT_TEXT:-PDFTOTEXT EMBEDDED TEXT LAYER 0123456789}"
""",
    "pdftoppm": """
log_line pdftoppm "$@"
if [ "$FAKE_PDFTOPPM_MODE" = "error" ]; then
    echo "pdftoppm boom" >&2
    exit 4
fi
out=""
last="-1"
prev=""
for a in "$@"; do
    if [ "$prev" = "-l" ]; then last="$a"; fi
    out="$a"
    prev="$a"
done
total="${FAKE_PDF_PAGES:-3}"
case "$last" in
    ''|*[!0-9]*) last="-1" ;;
esac
if [ "$last" -ge 0 ] && [ "$last" -lt "$total" ]; then total="$last"; fi
i=1
while [ "$i" -le "$total" ]; do
    printf 'PNGDATA%s' "$i" > "$out-$i.png"
    i=$((i + 1))
done
""",
    "ffmpeg": """
log_line ffmpeg "$@"
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
if [ "$FAKE_FFMPEG_MODE" = "error" ]; then
    echo "ffmpeg boom" >&2
    exit 1
fi
src=""
out=""
prev=""
for a in "$@"; do
    if [ "$prev" = "-i" ]; then src="$a"; fi
    out="$a"
    prev="$a"
done
if [ -z "$out" ]; then
    echo "ffmpeg: no output file" >&2
    exit 1
fi
printf 'RIFF....fake 16k mono wav' > "$out"
""",
    "whisper-cli": """
log_line whisper-cli "$@"
if [ -n "$FAKE_SLEEP" ]; then sleep "$FAKE_SLEEP"; fi
model=""; wav=""; lang=""; out=""
prev=""
for a in "$@"; do
    if [ "$prev" = "-m" ]; then model="$a"; fi
    if [ "$prev" = "-f" ]; then wav="$a"; fi
    if [ "$prev" = "-l" ]; then lang="$a"; fi
    if [ "$prev" = "-of" ]; then out="$a"; fi
    prev="$a"
done
if [ ! -f "$wav" ]; then
    echo "whisper: input wav missing: $wav" >&2
    exit 4
fi
if [ "$FAKE_WHISPER_MODE" = "error" ]; then
    echo "whisper boom" >&2
    exit 5
fi
if [ -z "$out" ]; then
    echo "whisper: no -of prefix" >&2
    exit 6
fi
printf 'LANG=%s MODEL=%s\\n' "$lang" "$model" >> "$FAKE_LOG"
if [ "$FAKE_WHISPER_MODE" = "empty" ]; then
    : > "$out.txt"
else
    printf '%s\\n' "${FAKE_WHISPER_TEXT:-FAKE TRANSKRİPT METNİ}" > "$out.txt"
fi
""",
}


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_tools(tmp_path, monkeypatch):
    """Fake tesseract/pdftotext/pdftoppm/ffmpeg/whisper-cli scripts."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "cli.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    for name, body in SCRIPT_BODIES.items():
        script = bin_dir / name
        script.write_text("#!/bin/sh\n" + PRELUDE + body, encoding="utf-8")
        script.chmod(0o755)

    def lines() -> list[str]:
        if not log.exists():
            return []
        return log.read_text(encoding="utf-8").splitlines()

    return SimpleNamespace(bin_dir=bin_dir, log=log, lines=lines)


def make_cfg(fake_tools, tmp_path, **overrides) -> ExtractConfig:
    values = dict(
        tesseract=str(fake_tools.bin_dir / "tesseract"),
        pdftotext=str(fake_tools.bin_dir / "pdftotext"),
        pdftoppm=str(fake_tools.bin_dir / "pdftoppm"),
        ffmpeg=str(fake_tools.bin_dir / "ffmpeg"),
        whisper_cli=str(fake_tools.bin_dir / "whisper-cli"),
        whisper_model=str(tmp_path / "models" / "ggml-base.bin"),
        timeout=10.0,
    )
    values.update(overrides)
    return ExtractConfig(**values)


def make_media_file(root: Path, data: bytes, suffix: str = ".webp") -> tuple[str, Path]:
    sha = hashlib.sha256(data).hexdigest()
    subdir = root / "media" / sha[:2]
    subdir.mkdir(parents=True, exist_ok=True)
    path = subdir / f"{sha}{suffix}"
    path.write_bytes(data)
    return sha, path


def make_main_db(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    """rows: (sha256, stored_path, mime)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(MAIN_MEDIA_SCHEMA)
    conn.executemany(
        "INSERT INTO media(sha256, path, mime) VALUES(?, ?, ?)", rows
    )
    conn.commit()
    conn.close()
    return path


def make_world(tmp_path, *, mime: str = "image/jpeg", data: bytes = b"media-bytes",
               stored_path: str | None = None, suffix: str = ".webp") -> SimpleNamespace:
    """Archive root + main DB with one media row + its stored file."""
    root = tmp_path / "root"
    sha, media_path = make_media_file(root, data, suffix=suffix)
    main_db = make_main_db(
        tmp_path / "db" / "wparchive.sqlite",
        [(sha, stored_path or str(media_path), mime)],
    )
    return SimpleNamespace(root=root, sha=sha, media_path=media_path, main_db=main_db)


def run(main_db, storage, sidecar, cfg=None, **kwargs) -> dict:
    return run_extraction(
        main_db_path=main_db, storage=storage, extract_db_path=sidecar,
        config=cfg, **kwargs,
    )


# ---------------------------------------------------------------------------
# Basics
# ---------------------------------------------------------------------------


def test_extract_db_path_layout_and_no_dirs_created(tmp_path):
    sidecar = extract_db_path(tmp_path)
    assert sidecar == tmp_path / "extract" / "text.sqlite"
    assert not (tmp_path / "extract").exists()  # no dirs until a write happens
    status = extraction_status(sidecar)
    assert status["built"] is False and status["count"] == 0
    assert not (tmp_path / "extract").exists()  # read-only status stays clean


def test_kind_for_mime_unit():
    assert kind_for_mime("image/jpeg") == "image"
    assert kind_for_mime("IMAGE/WEBP") == "image"
    assert kind_for_mime("audio/ogg; codecs=opus") == "audio"
    assert kind_for_mime("video/mp4") == "video"
    assert kind_for_mime("VIDEO/QuickTime") == "video"
    assert kind_for_mime("application/pdf") == "pdf"
    assert kind_for_mime("application/zip") is None
    assert kind_for_mime(None) is None
    assert kind_for_mime("") is None


def test_image_ocr_success(tmp_path, fake_tools):
    world = make_world(tmp_path, mime="image/jpeg")
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path)

    stats = run(world.main_db, str(world.root), sidecar, cfg)

    assert stats["scanned"] == 1 and stats["processed"] == 1
    assert stats["ok"] == 1 and stats["empty"] == 0
    assert stats["errors"] == 0 and stats["skipped"] == 0 and stats["missing"] == 0
    assert stats["kinds"] == {"image": 1}
    assert stats["elapsed"] >= 0.0

    row = extracted_text(sidecar, world.sha)
    assert row is not None
    assert row["status"] == "ok"
    assert row["text"] == "FAKE OCR TEXT"
    assert row["kind"] == "image"
    assert row["engine"] == "tesseract"
    assert row["lang"] == "tur+eng"
    assert row["chars"] == len(row["text"])
    assert row["error"] in (None, "")
    assert row["updated_at"]

    # tesseract was invoked as: <bin> <image> stdout -l tur+eng
    assert fake_tools.lines() == [
        f"tesseract {world.media_path} stdout -l tur+eng",
        "TP=",
    ]
    # sidecar file is private
    assert (sidecar.stat().st_mode & 0o777) == 0o600


def test_tessdata_prefix_env_passed(tmp_path, fake_tools):
    world = make_world(tmp_path)
    cfg = make_cfg(fake_tools, tmp_path, tessdata_prefix="/opt/tessdata")
    run(world.main_db, world.root, extract_db_path(world.root), cfg)
    assert "TP=/opt/tessdata" in fake_tools.lines()


def test_image_truncated_to_max_chars(tmp_path, fake_tools):
    monkey_world = make_world(tmp_path)
    cfg = make_cfg(fake_tools, tmp_path, max_chars=4)
    sidecar = extract_db_path(monkey_world.root)
    stats = run(monkey_world.main_db, monkey_world.root, sidecar, cfg, force=True)
    assert stats["ok"] == 1
    row = extracted_text(sidecar, monkey_world.sha)
    assert row["text"] == "FAKE"
    assert row["chars"] == 4
    assert row["status"] == "ok"  # truncation is still a successful extraction


def test_image_empty_output(tmp_path, fake_tools, monkeypatch):
    world = make_world(tmp_path)
    monkeypatch.setenv("FAKE_TESSERACT_MODE", "empty")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["empty"] == 1 and stats["ok"] == 0
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "empty"
    assert row["text"] == "" and row["chars"] == 0
    # empty results count as "done" and are not retried without force
    stats2 = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats2["processed"] == 0 and stats2["skipped"] == 1


def test_image_error_recorded_and_retried(tmp_path, fake_tools, monkeypatch):
    world = make_world(tmp_path)
    monkeypatch.setenv("FAKE_TESSERACT_MODE", "error")
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path)

    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1 and stats["processed"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error"
    assert "tesseract" in row["error"] and "boom" in row["error"]
    assert row["text"] == "" and row["engine"] == ""

    # rerun: errors are not retried by default
    stats2 = run(world.main_db, world.root, sidecar, cfg)
    assert stats2["processed"] == 0 and stats2["skipped"] == 1

    # rerun with retry_errors: attempted again, still failing
    stats3 = run(world.main_db, world.root, sidecar, cfg, retry_errors=True)
    assert stats3["processed"] == 1 and stats3["errors"] == 1

    # engine fixed -> retry succeeds
    monkeypatch.delenv("FAKE_TESSERACT_MODE")
    stats4 = run(world.main_db, world.root, sidecar, cfg, retry_errors=True)
    assert stats4["ok"] == 1 and stats4["errors"] == 0
    assert extracted_text(sidecar, world.sha)["status"] == "ok"


def test_image_timeout_recorded(tmp_path, fake_tools, monkeypatch):
    world = make_world(tmp_path)
    monkeypatch.setenv("FAKE_SLEEP", "5")
    cfg = make_cfg(fake_tools, tmp_path, timeout=0.3)
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error"
    assert "timed out after 0.3s" in row["error"]


def test_image_missing_file_skipped(tmp_path, fake_tools):
    root = tmp_path / "root"
    main_db = make_main_db(
        tmp_path / "db" / "wparchive.sqlite",
        [("a" * 64, str(root / "media" / "aa" / "gone.webp"), "image/png")],
    )
    sidecar = extract_db_path(root)
    cfg = make_cfg(fake_tools, tmp_path)

    stats = run(main_db, str(root), sidecar, cfg)
    assert stats["scanned"] == 1 and stats["processed"] == 1
    assert stats["missing"] == 1 and stats["errors"] == 0
    row = extracted_text(sidecar, "a" * 64)
    assert row["status"] == "skipped"
    assert "media file missing" in row["error"]
    # no engine was invoked
    assert fake_tools.lines() == []

    # skipped rows are not retried by default, but are with retry_errors
    stats2 = run(main_db, str(root), sidecar, cfg)
    assert stats2["processed"] == 0 and stats2["skipped"] == 1
    stats3 = run(main_db, str(root), sidecar, cfg, retry_errors=True)
    assert stats3["processed"] == 1 and stats3["missing"] == 1


def test_force_reprocesses_successful_rows(tmp_path, fake_tools):
    world = make_world(tmp_path)
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path)
    first = run(world.main_db, world.root, sidecar, cfg,
                now="2020-01-01T00:00:00+00:00")
    assert first["processed"] == 1
    updated_at = extracted_text(sidecar, world.sha)["updated_at"]
    assert updated_at == "2020-01-01T00:00:00+00:00"

    again = run(world.main_db, world.root, sidecar, cfg)
    assert again["processed"] == 0 and again["skipped"] == 1
    assert extracted_text(sidecar, world.sha)["updated_at"] == updated_at

    forced = run(world.main_db, world.root, sidecar, cfg, force=True)
    assert forced["processed"] == 1 and forced["skipped"] == 0
    assert extracted_text(sidecar, world.sha)["updated_at"] != updated_at


# ---------------------------------------------------------------------------
# PDFs
# ---------------------------------------------------------------------------


def test_pdf_embedded_text_no_ocr(tmp_path, fake_tools):
    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 fake")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["ok"] == 1 and stats["kinds"] == {"pdf": 1}
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "ok"
    assert row["kind"] == "pdf"
    assert row["engine"] == "pdftotext"
    assert "PDFTOTEXT EMBEDDED TEXT LAYER" in row["text"]
    # OCR engines never ran
    assert not any(line.startswith("tesseract ") for line in fake_tools.lines())
    assert fake_tools.lines()[0].startswith(
        f"pdftotext -layout {world.media_path} -"
    )


def test_pdf_short_text_falls_back_to_ocr(tmp_path, fake_tools, monkeypatch):
    scratch = tmp_path / "scratchtmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("FAKE_PDFTOTEXT_MODE", "empty")
    monkeypatch.setenv("FAKE_PDF_PAGES", "3")

    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 scan")
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path)
    stats = run(world.main_db, world.root, sidecar, cfg)

    assert stats["ok"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "ok"
    assert row["engine"] == "pdftoppm+tesseract"
    assert row["lang"] == "tur+eng"
    assert row["text"].count("FAKE OCR TEXT") == 3  # one per page, combined

    joined = "\n".join(fake_tools.lines())
    assert f"pdftoppm -png -r 200 -f 1 -l 10 {world.media_path}" in joined
    assert f"tesseract {scratch}" in joined  # page images live in a temp dir
    # temp dir was cleaned up: no page PNGs or other files left behind
    assert list(scratch.iterdir()) == []


def test_pdf_max_pdf_pages_respected(tmp_path, fake_tools, monkeypatch):
    monkeypatch.setenv("FAKE_PDFTOTEXT_MODE", "empty")
    monkeypatch.setenv("FAKE_PDF_PAGES", "5")  # fake PDF "has" 5 pages
    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 big")
    cfg = make_cfg(fake_tools, tmp_path, max_pdf_pages=2)
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["ok"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["text"].count("FAKE OCR TEXT") == 2  # capped at max_pdf_pages
    joined = "\n".join(fake_tools.lines())
    assert f"-l 2 {world.media_path}" in joined


def test_pdf_pdftotext_error_also_falls_back(tmp_path, fake_tools, monkeypatch):
    monkeypatch.setenv("FAKE_PDFTOTEXT_MODE", "error")
    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 x")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["ok"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["engine"] == "pdftoppm+tesseract"
    assert row["status"] == "ok"


def test_pdf_missing_pdftoppm_errors_cleanly(tmp_path, fake_tools, monkeypatch):
    monkeypatch.setenv("FAKE_PDFTOTEXT_MODE", "empty")  # force the OCR fallback
    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 scan")
    monkey_path = str(tmp_path / "no-such-dir" / "pdftoppm")
    cfg = make_cfg(fake_tools, tmp_path, pdftoppm=monkey_path)
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1 and stats["processed"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error"
    assert "OCR fallback unavailable" in row["error"]
    assert "pdftoppm" in row["error"]
    # no OCR ran, nothing crashed
    assert not any(line.startswith("tesseract ") for line in fake_tools.lines())


def test_pdf_missing_tesseract_errors_cleanly(tmp_path, fake_tools, monkeypatch):
    monkeypatch.setenv("FAKE_PDFTOTEXT_MODE", "empty")
    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 scan")
    cfg = make_cfg(
        fake_tools, tmp_path,
        tesseract=str(tmp_path / "no-such-dir" / "tesseract"),
    )
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1
    assert "OCR fallback unavailable" in extracted_text(sidecar, world.sha)["error"]


def test_pdf_pdftoppm_producing_no_pages_errors(tmp_path, fake_tools, monkeypatch):
    monkeypatch.setenv("FAKE_PDFTOTEXT_MODE", "empty")
    monkeypatch.setenv("FAKE_PDF_PAGES", "0")
    world = make_world(tmp_path, mime="application/pdf", data=b"%PDF-1.4 empty")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["errors"] == 1
    assert "no page images" in extracted_text(sidecar, world.sha)["error"]


# ---------------------------------------------------------------------------
# Audio / voice transcription
# ---------------------------------------------------------------------------


def make_model(tmp_path) -> Path:
    models = tmp_path / "models"
    models.mkdir(exist_ok=True)
    model = models / "ggml-base.bin"
    model.write_bytes(b"ggml-fake-model-bytes")
    return model


def test_audio_transcription_success(tmp_path, fake_tools, monkeypatch):
    scratch = tmp_path / "scratchtmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    model = make_model(tmp_path)
    world = make_world(tmp_path, mime="audio/ogg", data=b"ogg-bytes")
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path, whisper_model=str(model))

    stats = run(world.main_db, world.root, sidecar, cfg)

    assert stats["ok"] == 1 and stats["kinds"] == {"audio": 1}
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "ok"
    assert row["text"] == "FAKE TRANSKRİPT METNİ"
    assert row["kind"] == "audio"
    assert row["engine"] == "whisper"
    assert row["lang"] == "tr"

    lines = fake_tools.lines()
    # ffmpeg converted to 16 kHz mono WAV inside a temp dir...
    ffmpeg_line = next(line for line in lines if line.startswith("ffmpeg "))
    assert f"ffmpeg -y -i {world.media_path} -ar 16000 -ac 1 -c:a pcm_s16le" in ffmpeg_line
    wav_path = ffmpeg_line.split(" ")[-1]
    assert wav_path.endswith("audio.wav") and wav_path.startswith(str(scratch))
    # ...and whisper-cli got model/lang/output args plus the wav ffmpeg made
    whisper_line = next(line for line in lines if line.startswith("whisper-cli "))
    assert f"-m {model}" in whisper_line
    assert f"-f {wav_path}" in whisper_line
    assert "-l tr" in whisper_line and "-otxt" in whisper_line and "-nt" in whisper_line
    assert " -of " in whisper_line
    assert f"LANG=tr MODEL={model}" in "\n".join(lines)  # fake whisper echoes -l/-m
    # temp dir cleaned up (wav + transcript gone)
    assert list(scratch.iterdir()) == []


def test_audio_missing_model_errors_without_running_engines(tmp_path, fake_tools):
    world = make_world(tmp_path, mime="audio/ogg", data=b"ogg-bytes")
    cfg = make_cfg(
        fake_tools, tmp_path,
        whisper_model=str(tmp_path / "models" / "nope.bin"),
    )
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error"
    assert "whisper model not found" in row["error"]
    assert "ggml" in row["error"].lower() or "whisper_model" in row["error"]
    assert fake_tools.lines() == []  # ffmpeg/whisper never invoked


def test_audio_missing_binaries_error(tmp_path, fake_tools):
    world = make_world(tmp_path, mime="audio/ogg", data=b"ogg-bytes")
    make_model(tmp_path)
    sidecar = extract_db_path(world.root)

    missing_whisper = make_cfg(
        fake_tools, tmp_path,
        whisper_cli=str(tmp_path / "no-such-dir" / "whisper-cli"),
    )
    stats = run(world.main_db, world.root, sidecar, missing_whisper)
    assert stats["errors"] == 1
    assert "whisper_cli binary not found" in extracted_text(sidecar, world.sha)["error"]
    assert not any(line.startswith("ffmpeg ") for line in fake_tools.lines())

    missing_ffmpeg = make_cfg(
        fake_tools, tmp_path,
        ffmpeg=str(tmp_path / "no-such-dir" / "ffmpeg"),
    )
    stats2 = run(world.main_db, world.root, sidecar, missing_ffmpeg, force=True)
    assert stats2["errors"] == 1
    assert "ffmpeg binary not found" in extracted_text(sidecar, world.sha)["error"]
    assert not any(line.startswith("whisper-cli ") for line in fake_tools.lines())


def test_audio_engine_failures_recorded(tmp_path, fake_tools, monkeypatch):
    make_model(tmp_path)
    world = make_world(tmp_path, mime="audio/mpeg", data=b"mp3-bytes")
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path)

    monkeypatch.setenv("FAKE_FFMPEG_MODE", "error")
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error" and "ffmpeg" in row["error"]

    monkeypatch.delenv("FAKE_FFMPEG_MODE")
    monkeypatch.setenv("FAKE_WHISPER_MODE", "error")
    stats2 = run(world.main_db, world.root, sidecar, cfg, force=True)
    assert stats2["errors"] == 1
    row2 = extracted_text(sidecar, world.sha)
    assert row2["status"] == "error" and "whisper" in row2["error"]


def test_audio_whisper_empty_output(tmp_path, fake_tools, monkeypatch):
    make_model(tmp_path)
    world = make_world(tmp_path, mime="audio/ogg", data=b"ogg-bytes")
    monkeypatch.setenv("FAKE_WHISPER_MODE", "empty")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["empty"] == 1 and stats["ok"] == 0
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "empty" and row["text"] == ""


def test_audio_timeout_recorded(tmp_path, fake_tools, monkeypatch):
    make_model(tmp_path)
    world = make_world(tmp_path, mime="audio/ogg", data=b"ogg-bytes")
    monkeypatch.setenv("FAKE_SLEEP", "5")
    cfg = make_cfg(fake_tools, tmp_path, timeout=0.3)
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["errors"] == 1
    assert "timed out after 0.3s" in extracted_text(sidecar, world.sha)["error"]
    # whisper never ran because ffmpeg already timed out
    assert not any(line.startswith("whisper-cli ") for line in fake_tools.lines())


# ---------------------------------------------------------------------------
# Video transcription (audio track -> whisper)
# ---------------------------------------------------------------------------


def test_video_transcription_success(tmp_path, fake_tools, monkeypatch):
    scratch = tmp_path / "scratchtmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    model = make_model(tmp_path)
    world = make_world(tmp_path, mime="video/mp4", data=b"mp4-bytes", suffix=".mp4")
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path, whisper_model=str(model))

    stats = run(world.main_db, world.root, sidecar, cfg)

    assert stats["scanned"] == 1 and stats["processed"] == 1
    assert stats["ok"] == 1 and stats["kinds"] == {"video": 1}
    assert stats["scanned"] == (
        stats["ok"] + stats["empty"] + stats["errors"]
        + stats["missing"] + stats["skipped"]
    )
    row = extracted_text(sidecar, world.sha)
    assert row is not None
    assert row["status"] == "ok"
    assert row["text"] == "FAKE TRANSKRİPT METNİ"
    assert row["kind"] == "video"
    assert row["engine"] == "whisper"
    assert row["lang"] == "tr"
    assert row["chars"] == len(row["text"])

    lines = fake_tools.lines()
    # ffmpeg extracted the audio track (-vn) to 16 kHz mono WAV in a temp dir...
    ffmpeg_line = next(line for line in lines if line.startswith("ffmpeg "))
    assert (
        f"ffmpeg -y -i {world.media_path} -vn -ar 16000 -ac 1 -c:a pcm_s16le"
        in ffmpeg_line
    )
    wav_path = ffmpeg_line.split(" ")[-1]
    assert wav_path.endswith("audio.wav") and wav_path.startswith(str(scratch))
    # ...and whisper-cli transcribed exactly that wav
    whisper_line = next(line for line in lines if line.startswith("whisper-cli "))
    assert f"-m {model}" in whisper_line
    assert f"-f {wav_path}" in whisper_line
    assert "-l tr" in whisper_line and "-otxt" in whisper_line and "-nt" in whisper_line
    assert f"LANG=tr MODEL={model}" in "\n".join(lines)
    # temp dir cleaned up (wav + transcript gone)
    assert list(scratch.iterdir()) == []


def test_video_without_audio_track_errors_cleanly(tmp_path, fake_tools, monkeypatch):
    make_model(tmp_path)
    world = make_world(tmp_path, mime="video/mp4", data=b"silent-mp4", suffix=".mp4")
    monkeypatch.setenv("FAKE_FFMPEG_MODE", "error")  # e.g. "no audio stream"
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path)

    stats = run(world.main_db, world.root, sidecar, cfg)

    assert stats["errors"] == 1 and stats["ok"] == 0 and stats["processed"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error"
    assert row["kind"] == "video"
    assert "ffmpeg" in row["error"] and "audio track" in row["error"]
    assert "boom" in row["error"]  # ffmpeg's own message is kept
    # whisper never ran because ffmpeg already failed, and the run went on
    assert not any(line.startswith("whisper-cli ") for line in fake_tools.lines())

    # fixed engine -> forced retry succeeds
    monkeypatch.delenv("FAKE_FFMPEG_MODE")
    stats2 = run(world.main_db, world.root, sidecar, cfg, force=True)
    assert stats2["ok"] == 1 and stats2["errors"] == 0
    assert extracted_text(sidecar, world.sha)["status"] == "ok"


def test_video_silent_audio_yields_empty_transcript(tmp_path, fake_tools, monkeypatch):
    make_model(tmp_path)
    world = make_world(
        tmp_path, mime="video/quicktime", data=b"silent-mov", suffix=".mov"
    )
    monkeypatch.setenv("FAKE_WHISPER_MODE", "empty")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["empty"] == 1 and stats["ok"] == 0 and stats["errors"] == 0
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "empty"
    assert row["text"] == "" and row["chars"] == 0
    assert row["kind"] == "video" and row["engine"] == "whisper"


def test_selection_includes_video_rows(tmp_path, fake_tools):
    root = tmp_path / "root"
    isha, ipath = make_media_file(root, b"pic")
    vsha, vpath = make_media_file(root, b"clip", suffix=".mp4")
    asha, apath = make_media_file(root, b"voice", suffix=".ogg")
    main_db = make_main_db(tmp_path / "db" / "wparchive.sqlite", [
        (isha, str(ipath), "image/jpeg"),
        (vsha, str(vpath), "video/mp4"),
        (asha, str(apath), "audio/ogg"),
    ])
    make_model(tmp_path)
    sidecar = extract_db_path(root)

    stats = run(main_db, str(root), sidecar, make_cfg(fake_tools, tmp_path))

    assert stats["scanned"] == 3 and stats["ok"] == 3
    assert stats["kinds"] == {"image": 1, "audio": 1, "video": 1}
    assert extracted_text(sidecar, vsha)["kind"] == "video"
    assert extracted_text(sidecar, vsha)["status"] == "ok"
    # videos and audio share the whisper pipeline; ffmpeg ran once per media
    ffmpeg_lines = [l for l in fake_tools.lines() if l.startswith("ffmpeg ")]
    assert len(ffmpeg_lines) == 2
    assert any("-vn " in l for l in ffmpeg_lines)
    assert any("-vn " not in l for l in ffmpeg_lines)


def test_video_whisper_failure_recorded(tmp_path, fake_tools, monkeypatch):
    make_model(tmp_path)
    world = make_world(tmp_path, mime="video/webm", data=b"webm-bytes", suffix=".webm")
    monkeypatch.setenv("FAKE_WHISPER_MODE", "error")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["errors"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error" and row["kind"] == "video"
    assert "whisper" in row["error"]


# ---------------------------------------------------------------------------
# Sidecar read APIs, isolation, filters
# ---------------------------------------------------------------------------


def test_status_listing_and_text_for_message(tmp_path, fake_tools):
    root = tmp_path / "root"
    ok_sha, ok_path = make_media_file(root, b"image-one")
    empty_sha, empty_path = make_media_file(root, b"EMPTYOCR-marker", suffix=".png")
    err_sha, err_path = make_media_file(root, b"voice-one", suffix=".ogg")
    miss_sha, _ = make_media_file(root, b"image-gone")
    rows = [
        (ok_sha, str(ok_path), "image/jpeg"),
        (empty_sha, str(empty_path), "image/png"),
        (err_sha, str(err_path), "audio/ogg"),
        (miss_sha, str(root / "media" / "zz" / "vanished.webp"), "image/webp"),
    ]
    main_db = make_main_db(tmp_path / "db" / "wparchive.sqlite", rows)
    sidecar = extract_db_path(tmp_path / "root")
    cfg = make_cfg(fake_tools, tmp_path,
                   whisper_model=str(tmp_path / "models" / "nope.bin"))

    stats = run(main_db, tmp_path / "root", sidecar, cfg)
    assert stats["scanned"] == 4
    assert stats["ok"] == 1 and stats["empty"] == 1
    assert stats["errors"] == 1 and stats["missing"] == 1
    # documented invariant: scanned == ok+empty+errors+missing+skipped
    assert stats["scanned"] == (
        stats["ok"] + stats["empty"] + stats["errors"]
        + stats["missing"] + stats["skipped"]
    )

    status = extraction_status(sidecar)
    assert status["built"] is True
    assert status["count"] == 4
    assert status["ok"] == 1 and status["empty"] == 1
    assert status["error"] == 1 and status["skipped"] == 1
    assert status["total_chars"] == len("FAKE OCR TEXT")
    assert status["by_kind"]["image"]["count"] == 3
    assert status["by_kind"]["audio"]["count"] == 1
    assert status["updated_at"]

    assert len(list_extractions(sidecar)) == 4
    assert len(list_extractions(sidecar, status="error")) == 1
    assert list_extractions(sidecar, status="error")[0]["sha256"] == err_sha
    assert len(list_extractions(sidecar, kind="audio")) == 1
    assert len(list_extractions(sidecar, limit=2)) == 2
    with_text = list_extractions(sidecar, kind="image", include_text=True)
    texts = {r["sha256"]: r["text"] for r in with_text}
    assert texts[ok_sha] == "FAKE OCR TEXT"
    assert texts[empty_sha] == ""
    assert "text" not in list_extractions(sidecar, limit=1)[0]

    ok_row = text_for_message(sidecar, ok_sha)
    assert ok_row is not None and ok_row["text"] == "FAKE OCR TEXT"
    # empty extractions are "done" but useless for search
    assert text_for_message(sidecar, empty_sha)["status"] == "empty"
    assert text_for_message(sidecar, err_sha) is None  # errors are not exposed
    assert text_for_message(sidecar, "f" * 64) is None


def test_readonly_apis_never_create_files(tmp_path):
    missing = tmp_path / "deep" / "nested" / "text.sqlite"
    assert extraction_status(missing)["built"] is False
    assert extracted_text(missing, "a" * 64) is None
    assert text_for_message(missing, "a" * 64) is None
    assert list_extractions(missing) == []
    assert not (tmp_path / "deep").exists()  # nothing was created anywhere


def test_main_db_never_modified(tmp_path, fake_tools):
    world = make_world(tmp_path, mime="image/jpeg")

    def fingerprint(path: Path):
        st = path.stat()
        return (hashlib.sha256(path.read_bytes()).hexdigest(), st.st_size,
                st.st_mtime_ns)

    before = fingerprint(world.main_db)
    sidecar = extract_db_path(world.root)
    run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path),
        force=True, retry_errors=True)
    after = fingerprint(world.main_db)
    assert before == after
    # no journal/WAL leftovers next to the main DB
    assert sorted(p.name for p in world.main_db.parent.iterdir()) == [
        world.main_db.name
    ]


def test_shas_filter_limit_and_unknown_shas(tmp_path, fake_tools):
    root = tmp_path / "root"
    sha1, p1 = make_media_file(root, b"one")
    sha2, p2 = make_media_file(root, b"two", suffix=".ogg")
    sha3, p3 = make_media_file(root, b"three", suffix=".mp4")
    sha4, p4 = make_media_file(root, b"four", suffix=".pdf")
    main_db = make_main_db(tmp_path / "db" / "wparchive.sqlite", [
        (sha1, str(p1), "image/jpeg"),
        (sha2, str(p2), "audio/ogg"),
        (sha3, str(p3), "video/mp4"),  # selected like image/audio/pdf now
        (sha4, str(p4), "application/pdf"),
    ])
    sidecar = extract_db_path(root)
    cfg = make_cfg(fake_tools, tmp_path,
                   whisper_model=str(tmp_path / "models" / "nope.bin"))

    # unknown shas are ignored and cause no sidecar creation
    stats0 = run(main_db, str(root), sidecar, cfg, shas=["f" * 64])
    assert stats0["scanned"] == 0 and stats0["processed"] == 0
    assert not sidecar.exists()

    stats1 = run(main_db, str(root), sidecar, cfg, shas=[sha1.upper(), sha2])
    assert stats1["scanned"] == 2
    assert stats1["kinds"] == {"image": 1, "audio": 1}
    assert extracted_text(sidecar, sha1)["status"] == "ok"
    assert extracted_text(sidecar, sha2)["status"] == "error"  # no model file

    # limit caps the examined candidates; both shas already have rows, so the
    # single candidate (whichever sorts first) is skipped without a re-run
    stats2 = run(main_db, str(root), sidecar, cfg, shas=[sha1, sha2], limit=1)
    assert stats2["scanned"] == 1 and stats2["processed"] == 0
    assert stats2["skipped"] == 1

    stats3 = run(main_db, str(root), sidecar, cfg, limit=5)
    assert stats3["scanned"] == 4  # video rows are selected too
    assert stats3["processed"] == 2  # the pending pdf and video rows
    assert stats3["ok"] == 1 and stats3["errors"] == 1
    assert extracted_text(sidecar, sha4)["status"] == "ok"
    # the video row was attempted with kind "video" and errored on the model
    video_row = extracted_text(sidecar, sha3)
    assert video_row["kind"] == "video" and video_row["status"] == "error"
    assert "whisper model not found" in video_row["error"]


def test_progress_callback_called_for_every_candidate(tmp_path, fake_tools):
    root = tmp_path / "root"
    shas = []
    for i in range(3):
        sha, _ = make_media_file(root, f"item-{i}".encode())
        shas.append(sha)
    main_db = make_main_db(tmp_path / "db" / "wparchive.sqlite", [
        (sha, str(root / "media" / sha[:2] / f"{sha}.webp"), "image/jpeg")
        for sha in shas
    ])
    sidecar = extract_db_path(root)
    calls: list[tuple[int, int]] = []
    stats = run(main_db, str(root), sidecar, make_cfg(fake_tools, tmp_path),
                progress=lambda done, total: calls.append((done, total)))
    assert calls == [(1, 3), (2, 3), (3, 3)]
    assert stats["scanned"] == 3

    # second run: every candidate still reports progress as skipped
    calls2: list[tuple[int, int]] = []
    run(main_db, str(root), sidecar, make_cfg(fake_tools, tmp_path),
        progress=lambda done, total: calls2.append((done, total)))
    assert calls2 == [(1, 3), (2, 3), (3, 3)]


def test_now_param_sets_updated_at(tmp_path, fake_tools):
    world = make_world(tmp_path)
    sidecar = extract_db_path(world.root)
    run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path),
        now="2020-05-06T07:08:09+00:00")
    assert extracted_text(sidecar, world.sha)["updated_at"] == \
        "2020-05-06T07:08:09+00:00"


def test_disabled_config_is_a_noop(tmp_path, fake_tools):
    world = make_world(tmp_path)
    sidecar = extract_db_path(world.root)
    cfg = make_cfg(fake_tools, tmp_path, enabled=False)
    stats = run(world.main_db, world.root, sidecar, cfg)
    assert stats["processed"] == 0 and stats["scanned"] == 0
    assert stats.get("disabled") is True
    assert not sidecar.exists()
    assert fake_tools.lines() == []


def test_missing_main_db_raises(tmp_path, fake_tools):
    with pytest.raises(FileNotFoundError):
        run(tmp_path / "nope.sqlite", tmp_path, extract_db_path(tmp_path),
            make_cfg(fake_tools, tmp_path))


def test_extract_media_alias(tmp_path, fake_tools):
    world = make_world(tmp_path)
    stats = extract_media(
        main_db_path=world.main_db, storage=str(world.root),
        extract_db_path=extract_db_path(world.root),
        config=make_cfg(fake_tools, tmp_path),
    )
    assert stats["ok"] == 1


# ---------------------------------------------------------------------------
# Storage resolution variants
# ---------------------------------------------------------------------------


def test_storage_config_object_resolver(tmp_path, fake_tools):
    world = make_world(tmp_path)
    storage = StorageConfig(root=world.root)
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, storage, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["ok"] == 1
    assert f"tesseract {world.media_path}" in fake_tools.lines()[0]


def test_plain_root_resolver_legacy_and_relative_paths(tmp_path, fake_tools):
    root = tmp_path / "root"
    # legacy absolute path from another machine: falls back to root/media tail
    sha1, real1 = make_media_file(root, b"legacy-image")
    # relative stored path: resolved against the root directly
    sha2_data = b"relative-image"
    sha2 = hashlib.sha256(sha2_data).hexdigest()
    rel_dir = root / "media" / "custom"
    rel_dir.mkdir(parents=True)
    rel_file = rel_dir / f"{sha2}.jpg"
    rel_file.write_bytes(sha2_data)
    main_db = make_main_db(tmp_path / "db" / "wparchive.sqlite", [
        (sha1, f"/mnt/wparsiv/media/{sha1[:2]}/{sha1}.webp", "image/webp"),
        (sha2, "media/custom/" + rel_file.name, "image/jpeg"),
    ])
    sidecar = extract_db_path(root)
    stats = run(main_db, str(root), sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["scanned"] == 2 and stats["ok"] == 2
    assert extracted_text(sidecar, sha1)["status"] == "ok"
    assert extracted_text(sidecar, sha2)["status"] == "ok"
    assert f"tesseract {real1}" in "\n".join(fake_tools.lines())
    assert f"tesseract {rel_file}" in "\n".join(fake_tools.lines())


def test_unresolvable_media_reports_skipped(tmp_path, fake_tools):
    main_db = make_main_db(tmp_path / "db" / "wparchive.sqlite", [
        ("b" * 64, "/mnt/nowhere/media/bb/gone.webp", "image/webp"),
    ])
    sidecar = extract_db_path(tmp_path / "root")
    stats = run(main_db, str(tmp_path / "root"), sidecar,
                make_cfg(fake_tools, tmp_path))
    assert stats["missing"] == 1
    row = extracted_text(sidecar, "b" * 64)
    assert row["status"] == "skipped"
    assert "media file missing" in row["error"]


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def test_from_mapping_flat_section_and_base():
    cfg = ExtractConfig.from_mapping({
        "extract": {
            "tesseract": "/opt/tess/t",
            "timeout": "45.5",
            "max_pdf_pages": "3",
            "enabled": False,
            "unknown_key": "ignored",
        },
        "other_section": {"x": 1},
    })
    assert cfg.tesseract == "/opt/tess/t"
    assert cfg.timeout == 45.5 and isinstance(cfg.timeout, float)
    assert cfg.max_pdf_pages == 3 and isinstance(cfg.max_pdf_pages, int)
    assert cfg.enabled is False
    # untouched keys keep defaults
    assert cfg.ocr_langs == "tur+eng"
    assert cfg.whisper_model.endswith("ggml-base.bin")

    flat = ExtractConfig.from_mapping({"ocr_langs": "eng"})
    assert flat.ocr_langs == "eng" and flat.tesseract == "tesseract"

    base = ExtractConfig(timeout=5.0, max_chars=99)
    merged = ExtractConfig.from_mapping({"max_chars": 11}, base=base)
    assert merged.timeout == 5.0 and merged.max_chars == 11


def test_from_mapping_coerces_bools_and_floats():
    cfg = ExtractConfig.from_mapping({
        "enabled": 1, "timeout": 10, "max_chars": "500",
        "whisper_lang": 42,
    })
    assert cfg.enabled is True
    assert cfg.timeout == 10.0
    assert cfg.max_chars == 500
    assert cfg.whisper_lang == "42"


def test_default_config_values():
    cfg = ExtractConfig()
    assert cfg.enabled is True
    assert cfg.tesseract == "tesseract"
    assert cfg.ocr_langs == "tur+eng"
    assert cfg.pdftotext == "pdftotext"
    assert cfg.pdftoppm == "pdftoppm"
    assert cfg.ffmpeg == "ffmpeg"
    assert cfg.whisper_cli == "whisper-cli"
    assert cfg.whisper_model == "~/.local/share/wparchive/models/ggml-base.bin"
    assert cfg.whisper_lang == "tr"
    assert cfg.max_chars == 20000
    assert cfg.timeout == 300.0
    assert cfg.max_pdf_pages == 10
    assert cfg.pdf_min_chars == 20
    assert cfg.tessdata_prefix == ""


# ---------------------------------------------------------------------------
# WebP conversion (portable tesseract without WebP decoder)
# ---------------------------------------------------------------------------


def test_webp_image_converted_to_png_before_tesseract(tmp_path, fake_tools):
    from PIL import Image

    world = make_world(tmp_path, mime="image/webp")
    # Replace the dummy payload with a real WebP file at the DB-registered path.
    Image.new("RGB", (40, 20), (255, 255, 255)).save(world.media_path, format="WEBP")
    assert world.media_path.read_bytes()[:4] == b"RIFF"

    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["processed"] == 1 and stats["ok"] == 1 and stats["errors"] == 0

    tlines = [line for line in fake_tools.lines() if line.startswith("tesseract ")]
    assert len(tlines) == 1
    assert str(world.media_path) not in tlines[0]
    assert tlines[0].split()[1].endswith(".png")
    assert "stdout -l tur+eng" in tlines[0]
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "ok" and row["engine"] == "tesseract"
    assert "FAKE OCR TEXT" in row["text"]


def test_webp_decode_failure_records_clear_error(tmp_path, fake_tools):
    world = make_world(tmp_path, mime="image/webp")
    # RIFF/WEBP magic but invalid bytes: Pillow conversion must fail cleanly.
    world.media_path.write_bytes(b"RIFF\x10\x00\x00\x00WEBPbroken")
    sidecar = extract_db_path(world.root)
    stats = run(world.main_db, world.root, sidecar, make_cfg(fake_tools, tmp_path))
    assert stats["processed"] == 1 and stats["errors"] == 1
    row = extracted_text(sidecar, world.sha)
    assert row["status"] == "error"
    assert "WebP" in row["error"] or "convert" in row["error"]
    assert not any(line.startswith("tesseract ") for line in fake_tools.lines())
