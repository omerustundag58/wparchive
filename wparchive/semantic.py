"""Local semantic search backed by embeddings stored outside the main DB.

Embeddings are produced by a local llama.cpp ``llama-server`` (OpenAI-style
``/v1/embeddings`` endpoint) running a multilingual GGUF model such as
Qwen3-Embedding-0.6B. If no external ``[semantic] url`` is configured,
wparchive lazily starts a private llama-server on 127.0.0.1 and stops it at
process exit.

The vector index lives in ``<root>/semantic/embeddings.sqlite`` — a separate,
rebuildable database. The main archive DB and its backups stay unchanged, and
semantic queries never write to either database.
"""

from __future__ import annotations

import array
import atexit
import hashlib
import json
import logging
import math
import os
import shutil
import sqlite3
import subprocess
import sys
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
    return f"{cfg.model}:d{int(cfg.dimensions)}:c{int(cfg.max_chars)}"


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
    arr = array.array("f")
    arr.frombytes(blob)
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
"""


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
            if self.conn.in_transaction:
                raise SemanticUnavailable(
                    "semantic index is not initialized; run: wparchive semantic-index"
                ) from exc
            raise SemanticUnavailable(
                "semantic index is not initialized; run: wparchive semantic-index"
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
            self.conn.execute("DELETE FROM meta")

    def delete_other_models(self, model: str, dims: int) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM embeddings WHERE model != ? OR dims != ?", (model, dims)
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

    def vectors(self, model: str, dims: int) -> dict[int, bytes]:
        rows = self.conn.execute(
            "SELECT message_id, vector FROM embeddings WHERE model = ? AND dims = ?",
            (model, dims),
        ).fetchall()
        return {int(r["message_id"]): bytes(r["vector"]) for r in rows}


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
        self._lock = threading.Lock()
        self._closed = False

    def _is_healthy(self) -> bool:
        try:
            with urllib.request.urlopen(_health_url(self.url), timeout=1.5) as resp:
                if resp.status != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8"))
                return isinstance(data, dict) and data.get("status") == "ok"
        except Exception:  # noqa: BLE001
            return False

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
        if self._is_healthy():
            return
        if self.cfg.url.strip():
            raise SemanticUnavailable(
                f"embedding server at {self.cfg.url} is not reachable; "
                "start it or clear [semantic] url"
            )
        with self._lock:
            if self._is_healthy():
                return
            binary = self._resolve_binary()
            model_path = Path(self.cfg.model_path).expanduser()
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
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            atexit.register(self.close)
            deadline = time.monotonic() + 60.0
            exited_at: float | None = None
            while time.monotonic() < deadline:
                if self._is_healthy():
                    if self._proc.poll() is not None:
                        # Another process won the port race and is serving.
                        self._proc = None
                    return
                if self._proc.poll() is not None:
                    if exited_at is None:
                        exited_at = time.monotonic()
                    # Could be a parallel wparchive process starting the
                    # same local server: give its health check a moment.
                    if time.monotonic() - exited_at > 5.0:
                        rc = self._proc.returncode
                        self._proc = None
                        raise SemanticUnavailable(
                            f"llama-server exited during startup (rc={rc}); "
                            "check [semantic] model_path / llama_server"
                        )
                time.sleep(0.2)
            self.close()
            raise SemanticUnavailable("llama-server did not become healthy within 60s")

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
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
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
    db = _SemanticDB(cfg.storage.semantic_db_path, readonly=False)
    try:
        db.conn.executescript(_SEMANTIC_SCHEMA)
        db.conn.commit()
        meta = {}
        try:
            meta = db.meta()
        except SemanticUnavailable:
            meta = {}
        old_sig = meta.get("signature")
        if rebuild or (old_sig and old_sig != sig):
            db.clear()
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
        stats = {
            "total_messages": len(sources),
            "eligible": len(seen),
            "existing": len(existing),
            "stale_removed": len(stale),
            "to_embed": len(pending),
            "embedded": 0,
            "batches": 0,
            "model": sem.model,
            "dimensions": dims,
        }
        if pending:
            eng = engine if engine is not None else EmbeddingEngine(sem)
            owned = engine is None
            try:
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
                    if progress:
                        progress(stats["embedded"], len(pending))
            finally:
                if owned:
                    eng.close()
        indexed = db.count(sem.model, dims)
        now = utcnow_iso()
        db.set_meta({
            "signature": sig,
            "model": sem.model,
            "dimensions": str(dims),
            "max_chars": str(int(sem.max_chars)),
            "pooling": sem.pooling,
            "indexed_at": now,
            "count": str(indexed),
        })
        stats["indexed"] = indexed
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
        if meta.get("signature") and meta.get("signature") != index_signature(sem):
            info["stale_config"] = True
        info["built_model"] = meta.get("model")
        info["built_dimensions"] = (
            int(meta["dimensions"]) if meta.get("dimensions", "").isdigit() else None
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
) -> tuple[list[tuple[sqlite3.Row, float]], dict]:
    """Rank messages matching filters by cosine similarity to the query."""
    sem = cfg.semantic
    if not sem.enabled:
        raise SemanticUnavailable("semantic search is disabled ([semantic] enabled = true)")
    q = (query or "").strip()
    if not q:
        raise ValueError("semantic search query must not be empty")
    db = _SemanticDB(cfg.storage.semantic_db_path, readonly=True)
    try:
        try:
            meta = db.meta()
        except SemanticUnavailable:
            raise
        sig = index_signature(sem)
        if not meta.get("signature") or meta.get("signature") != sig:
            if not meta.get("signature"):
                raise SemanticUnavailable(
                    "semantic index is empty; run: wparchive semantic-index"
                )
            raise SemanticUnavailable(
                "semantic index was built with a different model/dimensions; "
                "run: wparchive semantic-index --rebuild"
            )
        dims = int(meta.get("dimensions") or sem.dimensions)
        vectors = db.vectors(sem.model, dims)
        if not vectors:
            raise SemanticUnavailable(
                "semantic index is empty; run: wparchive semantic-index"
            )
    finally:
        db.close()

    eng = engine if engine is not None else EmbeddingEngine(sem)
    owned = engine is None
    try:
        qvec = finalize_vector(eng.embed_query(q), dims)
    finally:
        if owned:
            eng.close()

    rows = store.semantic_candidates(
        chat=chat, sender=sender, date_from=date_from, date_to=date_to,
        deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
    )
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
        if score >= threshold:
            scored.append((row, score))
    # score descending; preserve candidate order (newest first) on ties
    scored.sort(key=lambda item: int(item[0]["id"]), reverse=True)
    scored.sort(key=lambda item: item[1], reverse=True)
    info = {
        "model": sem.model,
        "dimensions": dims,
        "indexed_messages": int(meta.get("count") or len(vectors)),
        "indexed_at": meta.get("indexed_at"),
    }
    return scored, info
