"""Local semantic search backed by embeddings stored outside the main DB.

Embeddings are produced by a local llama.cpp ``llama-server`` (OpenAI-style
``/v1/embeddings`` endpoint) running a multilingual GGUF model such as
Qwen3-Embedding-0.6B. If no external ``[semantic] url`` is configured,
wparchive lazily starts a private llama-server on 127.0.0.1 and stops it at
process exit.

The vector index lives in ``<root>/semantic/embeddings.sqlite`` — a separate,
rebuildable database. Message vectors sit in ``embeddings`` (keyed by message
id); OCR/PDF/transcript text from the extraction sidecar
(``<root>/extract/text.sqlite``) is embedded in chunks into
``media_embeddings`` (keyed by media sha256 + chunk index). The main archive
DB and its backups stay unchanged, and semantic queries never write to either
database.
"""

from __future__ import annotations

import array
import atexit
import ctypes
import hashlib
import json
import logging
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import Config, SemanticConfig
from .normalize import utcnow_iso
from .store import Store

log = logging.getLogger("wparchive.semantic")


class SemanticUnavailable(RuntimeError):
    """Semantic search/indexing cannot run (missing index, model, server...)."""


def body_for_embedding(text: str | None, caption: str | None,
                       max_chars: int = 1200) -> str:
    """Message text used for embeddings: text + distinct caption, truncated."""
    parts: list[str] = []
    for value in (text, caption):
        value = " ".join(str(value or "").split())
        if value and value not in parts:
            parts.append(value)
    body = "\n".join(parts)
    if max_chars and max_chars > 0:
        body = body[:max_chars]
    return body


def text_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def index_signature(cfg: SemanticConfig) -> str:
    pooling = str(cfg.pooling or "").strip().lower()
    return (
        f"{cfg.model}:d{int(cfg.dimensions)}:c{int(cfg.max_chars)}:p{pooling}"
    )


def model_file_identity(cfg: SemanticConfig) -> dict[str, str]:
    """Cheap identity of the configured GGUF file (path, size, mtime)."""
    path = Path(cfg.model_path).expanduser()
    try:
        st = path.stat()
        return {
            "model_path": str(path.resolve()),
            "model_size": str(int(st.st_size)),
            "model_mtime_ns": str(int(st.st_mtime_ns)),
        }
    except OSError:
        return {
            "model_path": str(path.resolve()),
            "model_size": "",
            "model_mtime_ns": "",
        }


def _meta_model_matches(meta: dict, cfg: SemanticConfig) -> bool:
    ident = model_file_identity(cfg)
    return all(str(meta.get(k) or "") == ident[k] for k in (
        "model_path", "model_size", "model_mtime_ns",
    ))


_LIBC = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL(None)
    except OSError:  # pragma: no cover
        _LIBC = None


def _set_parent_death_signal() -> None:
    """Linux: ask the kernel to SIGTERM the child if the parent dies."""
    if _LIBC is None:
        return
    try:
        _LIBC.prctl(1, int(signal.SIGTERM), 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:  # noqa: BLE001
        pass


def normalize_vector(values) -> array.array:
    vals = [float(v) for v in values]
    if not vals:
        raise SemanticUnavailable("embedding server returned an empty vector")
    norm = math.sqrt(math.sumprod(vals, vals))
    if norm <= 0 or not math.isfinite(norm):
        raise SemanticUnavailable("embedding server returned a zero/non-finite vector")
    arr = array.array("f", (v / norm for v in vals))
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


def finalize_vector(values, dimensions: int) -> array.array:
    """Matryoshka truncation to `dimensions` + L2 normalization."""
    values = list(values)
    if dimensions <= 0:
        dimensions = len(values)
    if len(values) < dimensions:
        raise SemanticUnavailable(
            f"embedding has {len(values)} dimensions, config expects {dimensions}"
        )
    return normalize_vector(values[:dimensions])


def _vector_from_blob(blob: bytes) -> array.array:
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) % 4:
        raise SemanticUnavailable(
            "semantic index contains corrupt vector data; "
            "run: wparchive semantic-index --rebuild"
        )
    arr = array.array("f")
    try:
        arr.frombytes(blob)
    except ValueError as exc:
        raise SemanticUnavailable(
            "semantic index contains corrupt vector data; "
            "run: wparchive semantic-index --rebuild"
        ) from exc
    if sys.byteorder != "little":
        arr.byteswap()
    return arr


_SEMANTIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS embeddings(
    message_id INTEGER PRIMARY KEY,
    model TEXT NOT NULL,
    dims INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_embeddings_model ON embeddings(model, dims);
CREATE TABLE IF NOT EXISTS media_embeddings(
    sha256 TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    model TEXT NOT NULL,
    dims INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(sha256, chunk_index, model, dims)
);
CREATE INDEX IF NOT EXISTS idx_media_embeddings_model
    ON media_embeddings(model, dims);
"""

# Long OCR/transcript texts are chunked; this bounds pathological files
# (a 20k-char extraction never turns into hundreds of vectors).
MEDIA_MAX_CHUNKS = 16


def media_text_chunks(
    text: str | None, max_chars: int = 1200, max_chunks: int = MEDIA_MAX_CHUNKS,
) -> list[str]:
    """Split long OCR/transcript text into embedding-sized chunks.

    Lines are whitespace-collapsed and exact duplicate lines are dropped
    (OCR noise: repeated headers/footers), then the text is split at line
    boundaries into pieces of at most ``max_chars`` chars; over-long single
    lines are hard-split. The output is capped at ``max_chunks`` chunks, so
    truncation is deterministic. Empty/whitespace text yields [].
    """
    limit = int(max_chars or 0)
    lines: list[str] = []
    seen: set[str] = set()
    for raw in str(text or "").splitlines():
        line = " ".join(raw.split())
        if not line or line in seen:
            continue
        seen.add(line)
        lines.append(line)
    if not lines:
        return []
    if limit <= 0:  # chunking disabled: everything in one chunk
        return ["\n".join(lines)]
    chunks: list[str] = []
    current = ""
    for line in lines:
        while len(line) > limit:  # hard-split an oversized line
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    if max_chunks and max_chunks > 0 and len(chunks) > max_chunks:
        chunks = chunks[:max_chunks]
    return chunks


def sidecar_texts(extract_db: str | Path) -> dict[str, str]:
    """``{sha256: text}`` of status-ok extraction rows (read-only).

    Opens the extraction sidecar (``<root>/extract/text.sqlite``) in
    read-only mode; a missing, empty or broken sidecar simply yields no
    media text, so message indexing/search keep working without it.
    """
    path = Path(extract_db)
    if not path.is_file():
        return {}
    uri = "file:" + urllib.parse.quote(str(path.resolve())) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute(
            "SELECT sha256, text FROM extractions "
            "WHERE status = 'ok' AND text IS NOT NULL"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return {
        str(sha).strip().lower(): str(text or "")
        for sha, text in rows
        if str(text or "").strip()
    }


class _SemanticDB:
    def __init__(self, path: Path, *, readonly: bool):
        self.path = Path(path)
        if readonly:
            if not self.path.is_file():
                raise SemanticUnavailable(
                    "semantic index is not built yet; run: wparchive semantic-index"
                )
            uri = "file:" + urllib.parse.quote(str(self.path.resolve())) + "?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, timeout=30)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass
            self.conn = sqlite3.connect(self.path, timeout=30)
            self.conn.execute("PRAGMA journal_mode=DELETE")
            self.conn.execute("PRAGMA page_size=8192")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.executescript(_SEMANTIC_SCHEMA)
            self.conn.commit()
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass

    def meta(self) -> dict:
        try:
            rows = self.conn.execute("SELECT key, value FROM meta").fetchall()
        except sqlite3.Error as exc:
            if "no such table" in str(exc).lower():
                raise SemanticUnavailable(
                    "semantic index is not initialized; run: wparchive semantic-index"
                ) from exc
            raise SemanticUnavailable(
                f"semantic index is temporarily unreadable ({exc}); retry, or run: "
                "wparchive semantic-index --rebuild"
            ) from exc
        return {row["key"]: row["value"] for row in rows}

    def set_meta(self, values: dict[str, str]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(values.items()),
            )

    def clear(self) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM embeddings")
            self.conn.execute("DELETE FROM media_embeddings")
            self.conn.execute("DELETE FROM meta")

    def delete_other_models(self, model: str, dims: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM embeddings WHERE model != ? OR dims != ?", (model, dims)
            )
            self.conn.execute(
                "DELETE FROM media_embeddings WHERE model != ? OR dims != ?",
                (model, dims),
            )

    def hashes(self, model: str, dims: int) -> dict[int, str]:
        rows = self.conn.execute(
            "SELECT message_id, text_hash FROM embeddings WHERE model = ? AND dims = ?",
            (model, dims),
        ).fetchall()
        return {int(r["message_id"]): r["text_hash"] for r in rows}

    def delete_ids(self, ids: list[int]) -> None:
        if not ids:
            return
        with self.conn:
            self.conn.executemany(
                "DELETE FROM embeddings WHERE message_id = ?", [(i,) for i in ids]
            )

    def upsert_batch(self, rows: list[tuple], model: str, dims: int) -> None:
        now = utcnow_iso()
        with self.conn:
            self.conn.executemany(
                """INSERT INTO embeddings(message_id, model, dims, text_hash, vector, updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(message_id) DO UPDATE SET
                     model = excluded.model, dims = excluded.dims,
                     text_hash = excluded.text_hash, vector = excluded.vector,
                     updated_at = excluded.updated_at""",
                [(mid, model, dims, h, blob, now) for mid, h, blob in rows],
            )

    # ------------------------------------------------------- media embeddings
    def media_hashes(self, model: str, dims: int) -> dict[str, list[str]]:
        """sha256 -> [text_hash per chunk] ordered by chunk_index."""
        rows = self.conn.execute(
            "SELECT sha256, chunk_index, text_hash FROM media_embeddings "
            "WHERE model = ? AND dims = ? ORDER BY sha256, chunk_index",
            (model, dims),
        ).fetchall()
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(str(row["sha256"]), []).append(str(row["text_hash"]))
        return out

    def delete_media_shas(self, shas: list[str]) -> None:
        if not shas:
            return
        with self.conn:
            self.conn.executemany(
                "DELETE FROM media_embeddings WHERE sha256 = ?",
                [(s,) for s in shas],
            )

    def upsert_media_batch(self, rows: list[tuple], model: str, dims: int) -> None:
        """rows: (sha256, chunk_index, text_hash, vector_blob)."""
        now = utcnow_iso()
        with self.conn:
            self.conn.executemany(
                """INSERT INTO media_embeddings(sha256, chunk_index, model, dims,
                                                text_hash, vector, updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(sha256, chunk_index, model, dims) DO UPDATE SET
                     text_hash = excluded.text_hash, vector = excluded.vector,
                     updated_at = excluded.updated_at""",
                [(sha, idx, model, dims, h, blob, now)
                 for sha, idx, h, blob in rows],
            )

    def media_count(self, model: str, dims: int) -> tuple[int, int]:
        """(distinct media shas, total chunks) for one model/dims; (0, 0) when
        the media table is missing (indexes built by older versions)."""
        try:
            row = self.conn.execute(
                "SELECT COUNT(DISTINCT sha256) AS shas, COUNT(*) AS chunks "
                "FROM media_embeddings WHERE model = ? AND dims = ?",
                (model, dims),
            ).fetchone()
        except sqlite3.Error:
            return (0, 0)
        return int(row["shas"]), int(row["chunks"])

    def media_vectors_for_shas(
        self, shas, model: str, dims: int,
    ) -> dict[str, list[tuple[int, bytes]]]:
        """sha256 -> [(chunk_index, vector_blob), ...] ordered by chunk."""
        unique = sorted({str(s) for s in shas if s})
        if not unique:
            return {}
        out: dict[str, list[tuple[int, bytes]]] = {}
        try:
            # Stay well below SQLite's variable limit (999 on older builds).
            for start in range(0, len(unique), 800):
                chunk = unique[start:start + 800]
                placeholders = ",".join("?" for _ in chunk)
                rows = self.conn.execute(
                    f"SELECT sha256, chunk_index, vector FROM media_embeddings "
                    f"WHERE model = ? AND dims = ? AND sha256 IN ({placeholders}) "
                    f"ORDER BY sha256, chunk_index",
                    [model, dims, *chunk],
                ).fetchall()
                for row in rows:
                    out.setdefault(str(row["sha256"]), []).append(
                        (int(row["chunk_index"]), bytes(row["vector"]))
                    )
        except sqlite3.Error:
            return out  # media table absent (older index): no media hits
        return out

    def count(self, model: str | None = None, dims: int | None = None) -> int:
        sql = "SELECT COUNT(*) AS c FROM embeddings"
        params: list = []
        if model is not None:
            sql += " WHERE model = ?"
            params.append(model)
            if dims is not None:
                sql += " AND dims = ?"
                params.append(dims)
        return int(self.conn.execute(sql, params).fetchone()["c"])

    def vectors_for_ids(
        self, ids: list[int], model: str, dims: int,
    ) -> dict[int, bytes]:
        unique = [int(i) for i in dict.fromkeys(ids)]
        if not unique:
            return {}
        out: dict[int, bytes] = {}
        # Stay well below SQLite's variable limit (999 on older builds).
        for start in range(0, len(unique), 800):
            chunk = unique[start:start + 800]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT message_id, vector FROM embeddings "
                f"WHERE model = ? AND dims = ? AND message_id IN ({placeholders})",
                [model, dims, *chunk],
            ).fetchall()
            for row in rows:
                out[int(row["message_id"])] = bytes(row["vector"])
        return out

    def page_size(self) -> int:
        return int(self.conn.execute("PRAGMA page_size").fetchone()[0])

    def vacuum_with_page_size(self, page_size: int = 8192) -> bool:
        """Switch page size and compact the file (only for empty/rebuild DB)."""
        page_size = int(page_size)
        if self.page_size() == page_size:
            return False
        self.conn.commit()
        self.conn.execute(f"PRAGMA page_size={page_size}")
        self.conn.execute("VACUUM")
        self.conn.execute("PRAGMA journal_mode=DELETE")
        return True


def _health_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/health"


class EmbeddingEngine:
    """Client for llama-server's /v1/embeddings endpoint with lazy autostart."""

    def __init__(self, cfg: SemanticConfig, logger=None):
        self.cfg = cfg
        self.log = logger or log
        self.url = (
            cfg.url.strip().rstrip("/") if cfg.url.strip()
            else f"http://{cfg.host}:{int(cfg.port)}"
        )
        self._proc: subprocess.Popen | None = None
        self._stderr_file = None
        self._lock = threading.Lock()
        self._atexit_registered = False

    def _is_healthy(self) -> bool:
        try:
            with urllib.request.urlopen(_health_url(self.url), timeout=1.5) as resp:
                if resp.status != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8"))
                return isinstance(data, dict) and data.get("status") == "ok"
        except Exception:  # noqa: BLE001
            return False

    def _probe_model_path(self) -> tuple[bool, str]:
        """Return (ok, model_path_or_error) from llama-server's /props."""
        try:
            with urllib.request.urlopen(
                self.url.rstrip("/") + "/props", timeout=2.0
            ) as resp:
                if resp.status != 200:
                    return False, f"HTTP {resp.status}"
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        if not isinstance(data, dict):
            return False, "unexpected /props response"
        path = data.get("model_path") or data.get("model_alias")
        if not isinstance(path, str) or not path.strip():
            return False, "/props has no model_path"
        return True, path

    def _expected_model_path(self) -> Path:
        return Path(self.cfg.model_path).expanduser().resolve()

    def _ready_state(self) -> tuple[str, str]:
        """Classify the server: unhealthy / ok / mismatch / unverified."""
        if not self._is_healthy():
            return "unhealthy", ""
        ok, detail = self._probe_model_path()
        if not ok:
            return "unverified", detail
        served = Path(detail).expanduser()
        try:
            served = served.resolve()
        except OSError:
            pass
        expected = self._expected_model_path()
        if served != expected:
            return "mismatch", str(served)
        return "ok", str(served)

    def _identity_error(self, state: str, detail: str) -> str:
        if state == "mismatch":
            return (
                f"embedding server at {self.url} is serving a different model "
                f"({detail}); expected {self._expected_model_path()}"
            )
        return (
            f"could not verify the embedding model at {self.url} via /props "
            f"({detail}); refusing to use an unknown server"
        )

    def _stderr_tail(self) -> str:
        fh = self._stderr_file
        if fh is None:
            return ""
        try:
            fh.flush()
            fh.seek(0)
            data = fh.read()[-800:]
            if isinstance(data, bytes):
                return data.decode("utf-8", "replace").strip()
            return str(data).strip()
        except Exception:  # noqa: BLE001
            return ""

    def _close_stderr(self) -> None:
        fh = self._stderr_file
        self._stderr_file = None
        if fh is not None:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass

    def _resolve_binary(self) -> str:
        candidate = os.path.expanduser(self.cfg.llama_server)
        if os.sep in candidate:
            if not os.path.isfile(candidate):
                raise SemanticUnavailable(
                    f"llama-server binary not found: {candidate}; set [semantic] llama_server"
                )
            return candidate
        found = shutil.which(candidate)
        if not found:
            raise SemanticUnavailable(
                f"llama-server binary {candidate!r} not found in PATH; "
                "set [semantic] llama_server in config.toml"
            )
        return found

    def ensure_server(self) -> None:
        state, detail = self._ready_state()
        if state == "ok":
            return
        if state in ("mismatch", "unverified"):
            raise SemanticUnavailable(self._identity_error(state, detail))
        if self.cfg.url.strip():
            raise SemanticUnavailable(
                f"embedding server at {self.cfg.url} is not reachable; "
                "start it or clear [semantic] url"
            )
        with self._lock:
            state, detail = self._ready_state()
            if state == "ok":
                return
            if state in ("mismatch", "unverified"):
                raise SemanticUnavailable(self._identity_error(state, detail))
            binary = self._resolve_binary()
            model_path = Path(self.cfg.model_path).expanduser().resolve()
            if not model_path.is_file():
                raise SemanticUnavailable(
                    f"embedding model not found: {model_path}; set [semantic] model_path "
                    "or download a GGUF embedding model (see README)"
                )
            host = self.cfg.host
            port = int(self.cfg.port)
            cmd = [
                binary, "--model", str(model_path),
                "--host", host, "--port", str(port),
                "--embedding", "--pooling", self.cfg.pooling,
                "--ctx-size", "2048", "--batch-size", "2048",
                "--ubatch-size", "2048",
                "--threads", str(max(1, int(self.cfg.threads))),
                "--log-disable",
            ]
            self.log.info("starting local embedding server on %s:%s", host, port)
            self._stderr_file = tempfile.TemporaryFile()
            preexec = _set_parent_death_signal if _LIBC is not None else None
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self._stderr_file,
                start_new_session=True,
                preexec_fn=preexec,
            )
            if not self._atexit_registered:
                atexit.register(self.close)
                self._atexit_registered = True
            deadline = time.monotonic() + 60.0
            exited_at: float | None = None
            while time.monotonic() < deadline:
                state, detail = self._ready_state()
                if state == "ok":
                    if self._proc.poll() is not None:
                        # Another process won the port race and is serving.
                        self._proc = None
                        self._close_stderr()
                    return
                if state in ("mismatch", "unverified"):
                    if self._proc.poll() is not None:
                        self._proc = None
                        self._close_stderr()
                        raise SemanticUnavailable(
                            self._identity_error(state, detail)
                        )
                    self.close()
                    raise SemanticUnavailable(self._identity_error(state, detail))
                if self._proc.poll() is not None:
                    if exited_at is None:
                        exited_at = time.monotonic()
                    # Could be a parallel wparchive process starting the
                    # same local server: give its health check a moment.
                    if time.monotonic() - exited_at > 5.0:
                        rc = self._proc.returncode
                        tail = self._stderr_tail()
                        self._proc = None
                        self._close_stderr()
                        extra = f"; stderr: {tail}" if tail else ""
                        raise SemanticUnavailable(
                            f"llama-server exited during startup (rc={rc}){extra}; "
                            "check [semantic] model_path / llama_server"
                        )
                time.sleep(0.2)
            tail = self._stderr_tail()
            self.close()
            extra = f"; stderr: {tail}" if tail else ""
            raise SemanticUnavailable(
                f"llama-server did not become healthy within 60s{extra}"
            )

    def embed_texts(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        if not texts:
            return []
        if query:
            prefix = ""
            if self.cfg.query_instruction.strip():
                prefix = (
                    f"Instruct: {self.cfg.query_instruction.strip()}\nQuery: "
                )
            payload_texts = [prefix + t for t in texts]
        else:
            payload_texts = list(texts)
        self.ensure_server()
        body = json.dumps({"input": payload_texts}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url.rstrip("/") + "/v1/embeddings",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=float(self.cfg.timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            raise SemanticUnavailable(
                f"embedding server returned HTTP {exc.code}{': ' + detail if detail else ''}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise SemanticUnavailable(
                f"embedding server request failed: {type(exc).__name__}: {exc}"
            ) from exc
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) != len(texts):
            raise SemanticUnavailable("embedding server returned an unexpected response")
        try:
            items = sorted(items, key=lambda item: int(item.get("index", 0)))
            vectors = [item["embedding"] for item in items]
        except (KeyError, TypeError, ValueError) as exc:
            raise SemanticUnavailable("embedding server response has no vectors") from exc
        return vectors

    def embed_query(self, query: str) -> list[float]:
        vectors = self.embed_texts([query], query=True)
        return vectors[0]

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=5)
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    try:
                        proc.wait(timeout=1)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
        self._close_stderr()
        if self._atexit_registered:
            self._atexit_registered = False
            try:
                atexit.unregister(self.close)
            except Exception:  # noqa: BLE001
                pass


def build_index(
    store: Store,
    cfg: Config,
    *,
    rebuild: bool = False,
    batch_size: int | None = None,
    engine=None,
    progress=None,
) -> dict:
    """Create/update the semantic vector index incrementally."""
    sem = cfg.semantic
    if not sem.enabled:
        raise SemanticUnavailable("semantic search is disabled ([semantic] enabled = true)")
    dims = int(sem.dimensions)
    if dims <= 0:
        raise SemanticUnavailable("[semantic] dimensions must be > 0")
    batch = int(batch_size if batch_size is not None else sem.batch_size)
    batch = max(1, min(256, batch))
    sig = index_signature(sem)
    ident = model_file_identity(sem)
    db = _SemanticDB(cfg.storage.semantic_db_path, readonly=False)
    try:
        meta = {}
        try:
            meta = db.meta()
        except SemanticUnavailable:
            meta = {}
        old_sig = meta.get("signature")
        config_changed = bool(old_sig) and (
            old_sig != sig or not _meta_model_matches(meta, sem)
        )
        if rebuild or config_changed:
            db.clear()
        if db.page_size() != 8192 and db.count() == 0:
            db.vacuum_with_page_size(8192)
        db.delete_other_models(sem.model, dims)
        existing = db.hashes(sem.model, dims)
        sources = store.embedding_sources()
        seen: set[int] = set()
        pending: list[tuple[int, str, str]] = []
        for row in sources:
            body = body_for_embedding(row["text"], row["caption"], sem.max_chars)
            if not body:
                continue
            mid = int(row["id"])
            seen.add(mid)
            h = text_hash(body)
            if existing.get(mid) != h:
                pending.append((mid, body, h))
        stale = [mid for mid in existing if mid not in seen]
        db.delete_ids(stale)

        # Media text phase: OCR/PDF/transcript chunks from the extraction
        # sidecar, keyed by media sha256. A missing/unbuilt sidecar simply
        # contributes nothing; rebuild/config-change already cleared both
        # tables above.
        media_texts = sidecar_texts(cfg.storage.extract_db_path)
        existing_media = db.media_hashes(sem.model, dims)
        stale_media = [sha for sha in existing_media if sha not in media_texts]
        db.delete_media_shas(stale_media)
        pending_media: list[tuple[str, list[str], list[str]]] = []
        for sha in sorted(media_texts):
            chunks = media_text_chunks(media_texts[sha], sem.max_chars)
            hashes = [text_hash(c) for c in chunks]
            if existing_media.get(sha) != hashes:
                # Chunk boundaries changed: replace the whole media item.
                db.delete_media_shas([sha])
                pending_media.append((sha, chunks, hashes))

        stats = {
            "total_messages": len(sources),
            "eligible": len(seen),
            "existing": len(existing),
            "stale_removed": len(stale),
            "to_embed": len(pending),
            "embedded": 0,
            "batches": 0,
            "media_total": len(media_texts),
            "media_stale_removed": len(stale_media),
            "media_to_embed": sum(len(c) for _, c, _ in pending_media),
            "media_embedded": 0,
            "media_batches": 0,
            "model": sem.model,
            "dimensions": dims,
        }
        if pending or pending_media:
            eng = engine if engine is not None else EmbeddingEngine(sem)
            owned = engine is None
            try:
                total_work = len(pending) + stats["media_to_embed"]
                done_work = 0
                for start in range(0, len(pending), batch):
                    chunk = pending[start:start + batch]
                    vecs = eng.embed_texts([body for _, body, _ in chunk], query=False)
                    if len(vecs) != len(chunk):
                        raise SemanticUnavailable("embedding count mismatch")
                    rows = []
                    for (mid, _body, h), vec in zip(chunk, vecs):
                        arr = finalize_vector(vec, dims)
                        rows.append((mid, h, arr.tobytes()))
                    db.upsert_batch(rows, sem.model, dims)
                    stats["embedded"] += len(chunk)
                    stats["batches"] += 1
                    done_work += len(chunk)
                    if progress:
                        progress(done_work, total_work)
                media_items: list[tuple[str, int, str, str]] = []
                for sha, chunks, hashes in pending_media:
                    for idx, (text, h) in enumerate(zip(chunks, hashes)):
                        media_items.append((sha, idx, h, text))
                # Media OCR/transcript chunks are much longer than chat messages;
                # cap each embedding request so a 4-core MacBook CPU does not
                # exceed the per-request HTTP timeout.
                media_batch = max(1, min(batch, 4))
                for start in range(0, len(media_items), media_batch):
                    chunk = media_items[start:start + media_batch]
                    bodies = [text for _sha, _idx, _h, text in chunk]
                    vecs = eng.embed_texts(bodies, query=False)
                    if len(vecs) != len(chunk):
                        raise SemanticUnavailable("embedding count mismatch")
                    rows = []
                    for (sha, idx, h, _text), vec in zip(chunk, vecs):
                        arr = finalize_vector(vec, dims)
                        rows.append((sha, idx, h, arr.tobytes()))
                    db.upsert_media_batch(rows, sem.model, dims)
                    stats["media_embedded"] += len(chunk)
                    stats["media_batches"] += 1
                    done_work += len(chunk)
                    if progress:
                        progress(done_work, total_work)
            finally:
                if owned:
                    eng.close()
        indexed = db.count(sem.model, dims)
        media_shas, media_chunks = db.media_count(sem.model, dims)
        now = utcnow_iso()
        db.set_meta({
            "signature": sig,
            "model": sem.model,
            "dimensions": str(dims),
            "max_chars": str(int(sem.max_chars)),
            "pooling": sem.pooling,
            "model_path": ident["model_path"],
            "model_size": ident["model_size"],
            "model_mtime_ns": ident["model_mtime_ns"],
            "indexed_at": now,
            "count": str(indexed),
            "media_count": str(media_shas),
            "media_chunks": str(media_chunks),
        })
        stats["indexed"] = indexed
        stats["media_indexed"] = media_shas
        stats["media_chunks_indexed"] = media_chunks
        stats["indexed_at"] = now
        return stats
    finally:
        db.close()


def index_status(cfg: Config) -> dict:
    """Read-only status of the semantic index (never creates files)."""
    sem = cfg.semantic
    info = {
        "enabled": bool(sem.enabled),
        "model": sem.model,
        "dimensions": int(sem.dimensions),
        "built": False,
        "indexed_messages": 0,
        "indexed_media": 0,
        "indexed_media_chunks": 0,
        "indexed_at": None,
    }
    if not cfg.storage.semantic_db_path.is_file():
        return info
    try:
        db = _SemanticDB(cfg.storage.semantic_db_path, readonly=True)
    except SemanticUnavailable:
        return info
    try:
        meta = db.meta()
        info["built"] = bool(meta.get("signature"))
        info["indexed_at"] = meta.get("indexed_at")
        info["indexed_messages"] = db.count(sem.model, int(sem.dimensions))
        if meta.get("signature"):
            if meta.get("signature") != index_signature(sem) or not _meta_model_matches(
                meta, sem
            ):
                info["stale_config"] = True
        info["built_model"] = meta.get("model")
        info["built_pooling"] = meta.get("pooling")
        info["built_dimensions"] = (
            int(meta["dimensions"]) if meta.get("dimensions", "").isdigit() else None
        )
        info["indexed_media"], info["indexed_media_chunks"] = db.media_count(
            sem.model, int(sem.dimensions)
        )
    except Exception:  # noqa: BLE001
        pass
    finally:
        db.close()
    return info


def semantic_rank(
    store: Store,
    cfg: Config,
    query: str,
    *,
    chat: str | int | None = None,
    sender: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    deleted: bool | None = None,
    kind: str | None = None,
    msg_kind: str | None = None,
    has_media: bool | None = None,
    min_score: float | None = None,
    engine=None,
    include_reactions: bool = True,
) -> tuple[list[tuple[sqlite3.Row, float]], list[dict], dict]:
    """Rank messages AND media text (OCR/transcript) by cosine similarity.

    Returns ``(scored, media_hits, info)``: ``scored`` is the message ranking
    as before; ``media_hits`` are one entry per media sha256 whose indexed
    OCR/PDF/transcript chunk matches the query::

        {"sha256": str, "score": float, "chunk_index": int,
         "messages": [candidate rows linked to the media, newest first]}

    Media candidates inherit every filter through their linked messages (a
    media surfaces only when at least one linked message matches the usual
    chat/sender/date/deleted/kind/msg_kind/has_media filters), so the results
    are consistent with message ranking. Chunk hits collapse into one hit per
    sha256 (best chunk wins; lowest chunk index on ties) and ties between
    media break by sha256 ascending — both deterministic. Read-only: the
    semantic index is opened mode=ro and the extraction sidecar is not
    touched here at all.
    """
    sem = cfg.semantic
    if not sem.enabled:
        raise SemanticUnavailable("semantic search is disabled ([semantic] enabled = true)")
    q = (query or "").strip()
    if not q:
        raise ValueError("semantic search query must not be empty")
    db = _SemanticDB(cfg.storage.semantic_db_path, readonly=True)
    eng = None
    owned = False
    try:
        meta = db.meta()
        sig = index_signature(sem)
        if not meta.get("signature") or meta.get("signature") != sig:
            if not meta.get("signature"):
                raise SemanticUnavailable(
                    "semantic index is empty; run: wparchive semantic-index"
                )
            raise SemanticUnavailable(
                "semantic index was built with a different model/dimensions/pooling; "
                "run: wparchive semantic-index --rebuild"
            )
        if not _meta_model_matches(meta, sem):
            raise SemanticUnavailable(
                "semantic index was built with a different model file; "
                "run: wparchive semantic-index --rebuild"
            )
        dims = int(meta.get("dimensions") or sem.dimensions)
        indexed_total = db.count(sem.model, dims)
        indexed_media, indexed_media_chunks = db.media_count(sem.model, dims)
        if indexed_total <= 0 and indexed_media_chunks <= 0:
            raise SemanticUnavailable(
                "semantic index is empty; run: wparchive semantic-index"
            )

        eng = engine if engine is not None else EmbeddingEngine(sem)
        owned = engine is None
        try:
            qvec = finalize_vector(eng.embed_query(q), dims)
        finally:
            if owned:
                eng.close()
                eng = None

        rows = store.semantic_candidates(
            chat=chat, sender=sender, date_from=date_from, date_to=date_to,
            deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
            include_reactions=include_reactions,
        )
        media_msgs: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            sha = row["media_sha256"]
            if sha:
                media_msgs.setdefault(str(sha), []).append(row)
        vectors = db.vectors_for_ids([int(r["id"]) for r in rows], sem.model, dims)
        media_vecs = db.media_vectors_for_shas(
            list(media_msgs), sem.model, dims
        )
    finally:
        db.close()

    threshold = sem.min_score if min_score is None else float(min_score)
    scored: list[tuple[sqlite3.Row, float]] = []
    for row in rows:
        blob = vectors.get(int(row["id"]))
        if not blob:
            continue
        vec = _vector_from_blob(blob)
        if len(vec) != len(qvec):
            continue
        score = float(math.sumprod(vec, qvec))
        if math.isfinite(score) and score >= threshold:
            scored.append((row, score))
    # score descending; preserve candidate order (newest first) on ties
    scored.sort(key=lambda item: int(item[0]["id"]), reverse=True)
    scored.sort(key=lambda item: item[1], reverse=True)

    # Media hits: best matching chunk per media sha256.
    media_hits: list[dict] = []
    for sha, entries in media_vecs.items():
        best_score: float | None = None
        best_idx = 0
        for idx, blob in entries:
            vec = _vector_from_blob(blob)
            if len(vec) != len(qvec):
                continue
            score = float(math.sumprod(vec, qvec))
            if not math.isfinite(score):
                continue
            if best_score is None or score > best_score:
                best_score, best_idx = score, idx
        if best_score is None or best_score < threshold:
            continue
        media_hits.append({
            "sha256": sha,
            "score": best_score,
            "chunk_index": best_idx,
            "messages": media_msgs.get(sha, []),
        })
    # score descending; sha256 ascending on ties (deterministic)
    media_hits.sort(key=lambda hit: hit["sha256"])
    media_hits.sort(key=lambda hit: hit["score"], reverse=True)

    info = {
        "model": sem.model,
        "dimensions": dims,
        "indexed_messages": int(meta.get("count") or indexed_total),
        "indexed_at": meta.get("indexed_at"),
        "indexed_media": int(meta.get("media_count") or indexed_media),
        "indexed_media_chunks": int(meta.get("media_chunks") or indexed_media_chunks),
    }
    return scored, media_hits, info
