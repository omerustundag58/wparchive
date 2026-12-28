"""media.py tests: compression, EXIF GPS strip, dedup, ffmpeg paths."""

import io
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from wparchive import normalize as nz
from wparchive.media import MediaProcessor, compress_image, sha256_of


def jpeg_bytes(w=2400, h=1200, with_gps=True):
    exif = Image.Exif()
    exif[0x010F] = "TestCam"                      # Make
    exif[0x0132] = "2026:12:14 10:00:00"          # DateTime (kept)
    if with_gps:
        exif[0x8825] = {
            0: b"\x02\x03\x00\x00",
            1: "N", 2: (37.5, 30.0, 12.34),
            3: "W", 4: (25.2, 15.0, 56.78),
        }
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (120, 60, 30)).save(buf, "jpeg", quality=90, exif=exif.tobytes())
    return buf.getvalue()


FFMPEG = shutil.which("ffmpeg") is not None
FFPROBE = shutil.which("ffprobe") is not None

pytestmark_ffmpeg = pytest.mark.skipif(
    not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not available"
)


def make_processor(cfg, store):
    return MediaProcessor(cfg, store)


def test_compress_image_scales_and_strips_gps(cfg):
    data = jpeg_bytes(2400, 1200)
    out, ext, w, h = compress_image(data, cfg)
    assert ext == "webp"
    assert max(w, h) == 1600            # longest side clamped
    assert w == 1600 and h == 800       # aspect preserved
    im = Image.open(io.BytesIO(out))
    assert im.format == "WEBP"
    exif = im.getexif()
    assert 0x8825 not in exif                       # GPS pointer removed
    assert not (exif.get_ifd(0x8825) if 0x8825 in exif else {})
    assert exif.get(0x0132) == "2026:12:14 10:00:00"  # capture date kept
    assert exif.get(0x010F) == "TestCam"


def test_compress_image_small_untouched_dimensions(cfg):
    out, ext, w, h = compress_image(jpeg_bytes(800, 600, with_gps=False), cfg)
    assert (w, h) == (800, 600)
    assert ext == "webp"


def test_process_job_image_flow(cfg, store):
    proc = make_processor(cfg, store)
    media = nz.MediaRef(mime="image/jpeg", declared_size=1, width=2400, height=1200)
    raw = jpeg_bytes(2400, 1200, with_gps=False)
    sha = sha256_of(raw)

    got = proc.process_job(1, "m-img", media, "image", raw_bytes=raw)
    assert got == sha
    rec = store.get_media(sha)
    assert rec is not None and rec["compressed"] == 1
    assert rec["mime"] == "image/webp"
    path = cfg.storage.root / rec["path"]
    assert path.is_file()
    assert path.parent == cfg.storage.media_dir / sha[:2]
    # message row attached
    store.store_message(nz.normalize_message({"msg_id": "m-img", "chat_jid": "15550001111@s.whatsapp.net", "kind": "image"}))
    store.set_media_sha256(1, "m-img", sha)
    assert store.get_message_row(1, "m-img")["media_sha256"] == sha
    # dedup: same bytes again -> single file
    got2 = proc.process_job(1, "m-img2", media, "image", raw_bytes=raw)
    assert got2 == sha
    files = list((cfg.storage.media_dir / sha[:2]).iterdir())
    assert len(files) == 1


def test_process_job_sticker_and_document_asis(cfg, store):
    proc = make_processor(cfg, store)
    webp = io.BytesIO()
    Image.new("RGB", (300, 300), "red").save(webp, "WEBP")
    raw = webp.getvalue()
    sha = proc.process_job(1, "m-st", nz.MediaRef(mime="image/webp"), "sticker", raw_bytes=raw)
    rec = store.get_media(sha)
    assert rec["stored_size"] == len(raw)      # stored unchanged
    assert rec["compressed"] == 0

    doc = b"%PDF-1.4 fake document"
    sha2 = proc.process_job(
        1, "m-doc", nz.MediaRef(mime="application/pdf", filename="deneme.pdf"),
        "document", raw_bytes=doc,
    )
    rec2 = store.get_media(sha2)
    assert rec2["compressed"] == 0
    assert rec2["path"].endswith(".pdf")
    assert rec2["stored_size"] == len(doc)


def test_process_job_bigger_compressed_keeps_original(cfg, store, monkeypatch):
    import wparchive.media as media_mod

    # pretend compression makes it bigger -> original must be kept
    monkeypatch.setattr(
        media_mod, "compress_image", lambda data, c: (b"\x00" * 5000, "webp", 4, 4)
    )
    proc = make_processor(cfg, store)
    raw = jpeg_bytes(64, 64, with_gps=False)
    sha = proc.process_job(1, "m-big", nz.MediaRef(mime="image/jpeg"), "image", raw_bytes=raw)
    rec = store.get_media(sha)
    assert rec["compressed"] == 0
    assert rec["stored_size"] == len(raw)
    assert rec["mime"] == "image/jpeg"
    assert rec["path"].endswith(".jpg")


def test_download_failure_is_logged_not_fatal(cfg, store):
    proc = make_processor(cfg, store)

    def bad_downloader():
        raise RuntimeError("network down")

    proc._process_safe(1, "m-fail", nz.MediaRef(mime="image/jpeg"), "image", None, bad_downloader)
    # no media attached; event recorded
    with store._lock:
        ev = store._conn.execute(
            "SELECT kind, summary FROM events WHERE summary='RuntimeError'"
        ).fetchone()
    assert ev is not None and ev["kind"] == "media_error"
    assert store.get_message_row(1, "m-fail") is None


def _ffmpeg_run(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True
    )


def _probe(path):
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
         "-show_streams", str(path)],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    import json

    return json.loads(proc.stdout)


@pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not available")
def test_video_compression_720p(cfg, store):
    src = cfg.storage.tmp_dir / "src.mp4"
    _ffmpeg_run(
        ["-f", "lavfi", "-i", "testsrc=size=1280x960:rate=30:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(src)]
    )
    raw = src.read_bytes()
    proc = make_processor(cfg, store)
    sha = proc.process_job(
        1, "m-vid", nz.MediaRef(mime="video/mp4", duration=2.0), "video",
        raw_bytes=raw,
    )
    rec = store.get_media(sha)
    assert rec["compressed"] == 1
    assert rec["mime"] == "video/mp4"
    assert rec["height"] is not None and rec["height"] <= 720
    assert rec["height"] == 720                      # 960 -> 720
    assert rec["width"] == 960                       # aspect 4:3 preserved
    info = _probe(rec["path"])
    vcodec = next(s["codec_name"] for s in info["streams"] if s["codec_type"] == "video")
    acodec = next(s["codec_name"] for s in info["streams"] if s["codec_type"] == "audio")
    assert vcodec == "h264"
    assert acodec in ("aac",)


@pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not available")
def test_video_small_keeps_height(cfg, store):
    src = cfg.storage.tmp_dir / "small.mp4"
    _ffmpeg_run(
        ["-f", "lavfi", "-i", "testsrc=size=640x480:rate=30:duration=1",
         "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
         "-pix_fmt", "yuv420p", str(src)]
    )
    proc = make_processor(cfg, store)
    sha = proc.process_job(
        1, "m-vid2", nz.MediaRef(mime="video/mp4"), "video", raw_bytes=src.read_bytes()
    )
    rec = store.get_media(sha)
    assert rec["height"] <= 480


@pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not available")
def test_audio_opus(cfg, store):
    src = cfg.storage.tmp_dir / "tone.wav"
    _ffmpeg_run(
        ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "pcm_s16le", str(src)]
    )
    proc = make_processor(cfg, store)
    sha = proc.process_job(
        1, "m-aud", nz.MediaRef(mime="audio/wav"), "audio", raw_bytes=src.read_bytes()
    )
    rec = store.get_media(sha)
    assert rec["compressed"] == 1
    assert rec["path"].endswith(".opus")
    info = _probe(rec["path"])
    assert info["streams"][0]["codec_name"] == "opus"
    assert int(info["format"]["bit_rate"]) <= 32000
    assert rec["duration"] and 0.8 <= rec["duration"] <= 1.5


# ------------------------------------------------- history-skip & pacing

def iso_days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def test_history_media_skipped_by_default(cfg, store):
    """is_history items must NOT trigger a download (skip_history_media=true)."""
    proc = make_processor(cfg, store)
    calls = []

    def downloader():
        calls.append(1)
        return b"never downloaded"

    got = proc.process_job(
        1, "m-hist", nz.MediaRef(mime="image/jpeg"), "image",
        downloader=downloader, is_history=True, sent_at=iso_days_ago(1),
    )
    assert got is None
    assert calls == []
    with store._lock:
        n = store._conn.execute("SELECT COUNT(*) c FROM media").fetchone()["c"]
    assert n == 0


def test_live_media_unaffected_by_history_skip(cfg, store):
    """Live messages still download even though history media is skipped."""
    proc = make_processor(cfg, store)
    raw = jpeg_bytes(2400, 1200, with_gps=False)
    sha = proc.process_job(
        1, "m-live", nz.MediaRef(mime="image/jpeg"), "image",
        downloader=lambda: raw,
    )
    assert sha == sha256_of(raw)


def test_history_media_recent_downloaded_when_skip_disabled(cfg, store):
    cfg.media.skip_history_media = False
    proc = make_processor(cfg, store)
    raw = jpeg_bytes(2400, 1200, with_gps=False)
    sha = proc.process_job(
        1, "m-hist2", nz.MediaRef(mime="image/jpeg"), "image",
        downloader=lambda: raw, is_history=True, sent_at=iso_days_ago(2),
    )
    assert sha == sha256_of(raw)


def test_history_media_old_skipped_when_skip_disabled(cfg, store):
    cfg.media.skip_history_media = False
    proc = make_processor(cfg, store)
    got = proc.process_job(
        1, "m-hist3", nz.MediaRef(mime="image/jpeg"), "image",
        downloader=lambda: pytest.fail("must not download"),
        is_history=True, sent_at=iso_days_ago(30),
    )
    assert got is None


def test_history_media_unknown_age_skipped(cfg, store):
    cfg.media.skip_history_media = False
    proc = make_processor(cfg, store)
    got = proc.process_job(
        1, "m-hist4", nz.MediaRef(mime="image/jpeg"), "image",
        downloader=lambda: pytest.fail("must not download"),
        is_history=True, sent_at=None,
    )
    assert got is None


def test_download_pacing_live_uses_live_interval(cfg, store):
    proc = make_processor(cfg, store)
    cfg.media.min_interval_live = 0.25
    cfg.media.min_interval_history = 5.0
    calls = []
    proc._download(lambda: calls.append(1), nz.MediaRef())   # first: no wait
    t0 = time.monotonic()
    proc._download(lambda: calls.append(1), nz.MediaRef())
    live_gap = time.monotonic() - t0
    assert calls == [1, 1]
    assert 0.25 <= live_gap < 2.0    # live pacing applied, not the 5s history one


def test_download_pacing_history_uses_history_interval(cfg, store):
    proc = make_processor(cfg, store)
    cfg.media.min_interval_history = 0.3
    cfg.media.min_interval_live = 10.0
    media = nz.MediaRef(mime="image/jpeg")
    proc._download(lambda: None, media, is_history=True)     # first: no wait
    t0 = time.monotonic()
    proc._download(lambda: None, media, is_history=True)
    hist_gap = time.monotonic() - t0
    assert 0.3 <= hist_gap < 2.0     # history pacing applied, not the 10s live one


def test_download_timeout_abandons_and_reports(cfg, store):
    cfg.media.min_interval_live = 0.0     # keep the test fast
    cfg.media.download_timeout = 0.1
    proc = make_processor(cfg, store)

    def slow():
        time.sleep(0.5)
        return b"late"

    started = time.monotonic()
    proc._process_safe(
        1, "m-timeout", nz.MediaRef(mime="image/jpeg"), "image", None, slow,
    )
    assert time.monotonic() - started < 0.45   # did not wait for the slow body

    # the timeout surfaces as a media_error event; message stays media-less
    with store._lock:
        ev = store._conn.execute(
            "SELECT kind, summary FROM events WHERE summary='TimeoutError'"
        ).fetchone()
    assert ev is not None and ev["kind"] == "media_error"

    # while the abandoned download still runs, new downloads fail fast
    with pytest.raises(RuntimeError, match="still running"):
        proc._download(lambda: b"should-not-run", nz.MediaRef())

    # once the slow call finishes, the limiter recovers
    time.sleep(0.55)
    assert not proc.limiter.is_stuck()
    assert proc._download(lambda: b"ok", nz.MediaRef()) == b"ok"


def test_timeout_transfers_lock_without_concurrent_downloads(cfg, store):
    cfg.media.min_interval_live = 0.0
    cfg.media.download_timeout = 0.1
    p1 = make_processor(cfg, store)
    p2 = type(p1)(cfg, store, limiter=p1.limiter)   # shared across reconnect
    state = {"active": 0, "max_active": 0}
    guard = threading.Lock()
    finished = threading.Event()

    def slow():
        with guard:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(0.4)
        with guard:
            state["active"] -= 1
        finished.set()
        return b"late"

    with pytest.raises(TimeoutError):
        p1._download(slow, nz.MediaRef())
    # second processor sees the same stuck state and does not start a download
    with pytest.raises(RuntimeError, match="still running"):
        p2._download(lambda: b"nope", nz.MediaRef())
    assert finished.wait(2.0)
    time.sleep(0.05)
    assert state["max_active"] == 1
    assert p2._download(lambda: b"ok", nz.MediaRef()) == b"ok"


def test_shared_limiter_enforces_spacing_across_processors(cfg, store):
    cfg.media.min_interval_live = 0.2
    cfg.media.max_live_per_minute = 60
    p1 = make_processor(cfg, store)
    p2 = type(p1)(cfg, store, limiter=p1.limiter)
    starts: list[float] = []

    def call(proc):
        proc._download(lambda: starts.append(time.monotonic()), nz.MediaRef())

    first = threading.Thread(target=call, args=(p1,), daemon=True)
    first.start()
    deadline = time.monotonic() + 2.0
    while not starts and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(starts) == 1
    second = threading.Thread(target=call, args=(p2,), daemon=True)
    second.start()
    first.join(2.0)
    second.join(2.0)
    assert len(starts) == 2
    assert starts[1] - starts[0] >= 0.17


def test_shared_limiter_budget_across_processors(cfg, store):
    cfg.media.min_interval_live = 0.0
    cfg.media.max_live_per_minute = 1
    p1 = make_processor(cfg, store)
    p2 = type(p1)(cfg, store, limiter=p1.limiter)
    p1._download(lambda: None, nz.MediaRef())
    blocked = threading.Thread(
        target=p2._download, args=(lambda: None, nz.MediaRef()), daemon=True
    )
    blocked.start()
    blocked.join(0.3)
    assert blocked.is_alive()          # shared live budget is spent


def test_history_media_skip_happens_before_queueing(cfg, store):
    from datetime import UTC, datetime, timedelta

    cfg.media.skip_history_media = False
    proc = make_processor(cfg, store)
    submitted = []
    proc._executor.submit = lambda *a, **kw: submitted.append(a)
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    recent = datetime.now(UTC).isoformat()
    ref = nz.MediaRef(mime="image/jpeg")

    assert proc.submit(
        1, "m-old", ref, "image", is_history=True, sent_at=old,
    ) is False
    assert submitted == []
    assert proc._history_skipped == 1

    assert proc.submit(
        1, "m-new", ref, "image", is_history=True, sent_at=recent,
    ) is True
    assert len(submitted) == 1
    assert proc.submit(1, "m-live", ref, "image") is True
    assert len(submitted) == 2


# --------------------------------------------- per-minute cap (token bucket)

def test_download_per_minute_cap_blocks_when_budget_spent(cfg, store):
    """max_live_per_minute=2: the first two downloads start at once, but the
    third must block on the empty bucket (next token ~30s away), not burst."""
    cfg.media.min_interval_live = 0.0
    cfg.media.max_live_per_minute = 2
    proc = make_processor(cfg, store)
    calls = []

    def hit():
        calls.append(1)

    proc._download(hit, nz.MediaRef())
    proc._download(hit, nz.MediaRef())
    assert calls == [1, 1]
    assert proc._buckets["live"][0] < 1.0     # per-minute budget spent
    third = threading.Thread(
        target=proc._download, args=(hit, nz.MediaRef()), daemon=True
    )
    third.start()
    third.join(0.4)
    assert third.is_alive() and calls == [1, 1]   # still waiting for a token


def test_download_per_minute_cap_refills_after_a_minute(cfg, store):
    """The spent budget renews: ~60s later the bucket is full again."""
    cfg.media.min_interval_live = 0.0
    cfg.media.max_live_per_minute = 2
    proc = make_processor(cfg, store)
    calls = []

    def hit():
        calls.append(1)

    proc._download(hit, nz.MediaRef())
    proc._download(hit, nz.MediaRef())
    assert calls == [1, 1]
    # simulate one minute passing: the bucket refills to the full budget
    tokens, refill_at = proc._buckets["live"]
    proc._buckets["live"] = [tokens, refill_at - 60.0]
    third = threading.Thread(
        target=proc._download, args=(hit, nz.MediaRef()), daemon=True
    )
    third.start()
    third.join(2.0)
    assert not third.is_alive()               # refilled -> call went through
    assert calls == [1, 1, 1]


def test_download_per_minute_cap_is_separate_per_class(cfg, store):
    """Live and history-sync budgets are independent: a spent live budget
    must not throttle (or stall) history-sync downloads."""
    cfg.media.min_interval_live = 0.0
    cfg.media.min_interval_history = 0.0
    cfg.media.max_live_per_minute = 1
    proc = make_processor(cfg, store)
    calls = []
    proc._download(lambda: calls.append("live"), nz.MediaRef())
    done = threading.Event()

    def hist():
        proc._download(lambda: calls.append("hist"), nz.MediaRef(), is_history=True)
        done.set()

    t = threading.Thread(target=hist, daemon=True)
    t.start()
    assert done.wait(2.0)
    assert calls == ["live", "hist"]
    assert proc._buckets["live"][0] < 1.0 <= proc._buckets["history"][0]


def test_write_media_file_parallel_same_digest_stays_intact(cfg, store):
    proc = make_processor(cfg, store)
    digest = "d" * 64
    payload_a = b"A" * 1_000_000
    payload_b = b"B" * 1_000_000
    barrier = threading.Barrier(2)
    paths = []
    errors = []

    def writer(payload):
        barrier.wait()
        try:
            paths.append(proc._write_media_file(digest, "bin", payload))
        except BaseException as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(p,)) for p in (payload_a, payload_b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5.0)
    assert not errors
    assert len(paths) == 2
    final = paths[0]
    assert final.read_bytes() in (payload_a, payload_b)
    assert [p.name for p in final.parent.iterdir()] == [f"{digest}.bin"]
