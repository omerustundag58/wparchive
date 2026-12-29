"""Configuration loading (config.toml) and storage-path helpers.

Nothing here is hard-coded to a specific disk: the storage root always comes
from the config file (default: package-side config.toml).
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .extract import ExtractConfig
from .tasks import TaskConfig

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.toml"

DEFAULTS = {
    "session_db_name": "wparchive_neonize.db",
    "timezone": "Europe/Istanbul",
    "backup_keep_last": 24,
    "backup_keep_daily": 14,
    "backup_keep_weekly": 8,
    "image_max_side": 1600,
    "image_format": "webp",
    "image_quality": 78,
    "video_max_height": 720,
    "video_crf": 30,
    "audio_bitrate": "24k",
    "strip_gps": True,
    "host": "127.0.0.1",
    "port": 8080,
    "mcp_host": "127.0.0.1",
    "mcp_port": 8082,
    "api_token": "",
    "include": [],
    "exclude": [],
    "media_workers": 2,
    "media_min_interval": 1.0,          # legacy single knob (live fallback)
    "media_min_interval_live": 0.5,
    "media_min_interval_history": 3.0,
    "max_live_per_minute": 60,          # token-bucket cap, live downloads
    "max_history_per_minute": 10,       # token-bucket cap, history-sync media
    "media_download_timeout": 30.0,
    "skip_history_media": True,
    "history_media_max_age_days": 14,
    "disk_warn_pct": 90,
    "semantic_enabled": True,
    "semantic_model": "qwen3-embedding-0.6b",
    "semantic_model_path": "~/.local/share/wparchive/models/Qwen3-Embedding-0.6B-Q8_0.gguf",
    "semantic_llama_server": "llama-server",
    "semantic_url": "",
    "semantic_host": "127.0.0.1",
    "semantic_port": 8084,
    "semantic_pooling": "last",
    "semantic_dimensions": 512,
    "semantic_max_chars": 1200,
    "semantic_batch_size": 32,
    "semantic_threads": 8,
    "semantic_timeout": 120.0,
    "semantic_min_score": 0.65,
    "semantic_query_instruction": "Given a search query, retrieve relevant WhatsApp messages that answer the query",
    "extract_enabled": True,
    "extract_ocr_langs": "tur+eng",
    "extract_whisper_lang": "tr",
    "extract_timeout": 300.0,
    "tasks_min_confidence": 0.35,
    "tasks_include_deleted": False,
}


def _nested(d: dict, section: str, key: str, fallback):
    sec = d.get(section)
    if isinstance(sec, dict) and key in sec:
        return sec[key]
    return fallback


def _top_level(d: dict, key: str, fallback):
    """Read a top-level config key, tolerating the legacy placement where
    session_db_name / disk_warn_pct accidentally appeared under [chats]."""
    if key in d:
        return d[key]
    for section in ("chats", "storage"):
        sec = d.get(section)
        if isinstance(sec, dict) and key in sec:
            logging.getLogger("wparchive.config").warning(
                "config key %r found under [%s]; move it to the top level "
                "(before the first [section] header)", key, section,
            )
            return sec[key]
    return fallback


@dataclass
class StorageConfig:
    root: Path
    # Legacy key, kept so old config files still load; backup.py uses the
    # tiered policy below instead.
    keep_backups_days: int = 14
    backup_keep_last: int = 24
    backup_keep_daily: int = 14
    backup_keep_weekly: int = 8

    @property
    def db_path(self) -> Path:
        return self.root / "db" / "wparchive.sqlite"

    @property
    def media_dir(self) -> Path:
        return self.root / "media"

    @property
    def export_dir(self) -> Path:
        return self.root / "export"

    @property
    def backup_dir(self) -> Path:
        return self.root / "backup"

    @property
    def session_dir(self) -> Path:
        return self.root / "session"

    @property
    def tmp_dir(self) -> Path:
        return self.root / "tmp"

    @property
    def semantic_dir(self) -> Path:
        return self.root / "semantic"

    @property
    def semantic_db_path(self) -> Path:
        return self.semantic_dir / "embeddings.sqlite"

    @property
    def extract_dir(self) -> Path:
        return self.root / "extract"

    @property
    def extract_db_path(self) -> Path:
        return self.extract_dir / "text.sqlite"

    @property
    def tasks_dir(self) -> Path:
        return self.root / "tasks"

    @property
    def tasks_db_path(self) -> Path:
        return self.tasks_dir / "tasks.sqlite"

    def resolve_media_path(self, stored_path: str | Path) -> Path:
        """Resolve a media path stored in the DB.

        New rows store paths under the current root, but archives restored
        from another root still carry absolute paths such as
        ``/mnt/wparsiv/media/ab/<sha>.webp``. If the stored path is missing,
        fall back to the same ``media/...`` tail under the configured
        ``media_dir``.
        """
        path = Path(stored_path)
        if not path.is_absolute():
            path = self.root / path
        if path.is_file():
            return path
        parts = path.parts
        if "media" in parts:
            idx = len(parts) - 1 - parts[::-1].index("media")
            tail = parts[idx + 1:]
            if tail:
                candidate = self.media_dir.joinpath(*tail)
                if candidate.is_file():
                    return candidate
        return path


@dataclass
class MediaConfig:
    image_max_side: int = 1600
    image_format: str = "webp"
    image_quality: int = 78
    video_max_height: int = 720
    video_crf: int = 30
    audio_bitrate: str = "24k"
    strip_gps: bool = True
    workers: int = 2
    # Rate limiting: live messages and history-sync media have their own
    # pacing (the legacy min_interval is honored when the split keys are
    # absent from the config file).
    min_interval: float = 1.0
    min_interval_live: float = 0.5
    min_interval_history: float = 3.0
    # Per-minute download budget (token bucket) per class, on top of the
    # spacing above: no more than max_*_per_minute download_any() calls in
    # any 60s window.
    max_live_per_minute: int = 60
    max_history_per_minute: int = 10
    # Hard watchdog for one download_any() call (neonize/whatsmeow set no
    # timeout of their own — a stalled CDN GET could pin a worker forever).
    download_timeout: float = 30.0
    # History-sync media policy: WhatsApp CDN links of old messages are
    # usually expired, so downloading them only produces empty errors.
    # skip_history_media=true never downloads for history items; when set to
    # false, only messages younger than history_media_max_age_days are tried
    # (unknown age counts as old).
    skip_history_media: bool = True
    history_media_max_age_days: int = 14


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8080


@dataclass
class McpConfig:
    host: str = "127.0.0.1"
    port: int = 8082


@dataclass
class ApiConfig:
    # Shared bearer token for LAN-facing web/MCP HTTP endpoints. Empty means
    # no auth, which is only allowed when binding to loopback.
    token: str = ""


@dataclass
class SemanticConfig:
    enabled: bool = True
    model: str = "qwen3-embedding-0.6b"
    model_path: str = "~/.local/share/wparchive/models/Qwen3-Embedding-0.6B-Q8_0.gguf"
    llama_server: str = "llama-server"
    # Optional external embedding server (llama-server /v1/embeddings); when
    # empty, wparchive lazily starts a private llama-server on host:port.
    url: str = ""
    host: str = "127.0.0.1"
    port: int = 8084
    pooling: str = "last"
    dimensions: int = 512
    max_chars: int = 1200
    batch_size: int = 32
    threads: int = 8
    timeout: float = 120.0
    min_score: float = 0.65
    query_instruction: str = (
        "Given a search query, retrieve relevant WhatsApp messages "
        "that answer the query"
    )


@dataclass
class ChatsConfig:
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)


@dataclass
class Config:
    storage: StorageConfig
    media: MediaConfig
    web: WebConfig
    chats: ChatsConfig
    session_db_name: str = "wparchive_neonize.db"
    # IANA name of the local timezone used for date-only filters and the
    # *_local timestamp fields; archive storage itself always stays UTC.
    timezone: str = "Europe/Istanbul"
    disk_warn_pct: int = 90
    mcp: McpConfig = field(default_factory=McpConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    semantic: SemanticConfig = field(default_factory=SemanticConfig)
    extract: ExtractConfig = field(default_factory=ExtractConfig)
    tasks: TaskConfig = field(default_factory=TaskConfig)

    @property
    def session_db_path(self) -> Path:
        return self.storage.session_dir / self.session_db_name


def load_config(path: str | Path | None = None) -> Config:
    """Load config.toml. Unknown keys are ignored; missing keys get defaults."""
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    data: dict = {}
    if cfg_path.exists():
        with open(cfg_path, "rb") as fh:
            data = tomllib.load(fh)

    root = os.environ.get("WPARSIV_ROOT") or _nested(data, "storage", "root", "/mnt/wparsiv")
    storage = StorageConfig(
        root=Path(root),
        keep_backups_days=int(_nested(data, "storage", "keep_backups_days", 14)),
        backup_keep_last=int(
            _nested(data, "storage", "backup_keep_last", DEFAULTS["backup_keep_last"])
        ),
        backup_keep_daily=int(
            _nested(data, "storage", "backup_keep_daily", DEFAULTS["backup_keep_daily"])
        ),
        backup_keep_weekly=int(
            _nested(data, "storage", "backup_keep_weekly", DEFAULTS["backup_keep_weekly"])
        ),
    )
    # Legacy single rate-limit key: still honored when the split keys are
    # absent from the config file.
    legacy_interval = float(
        _nested(data, "media", "min_interval", DEFAULTS["media_min_interval"])
    )
    media = MediaConfig(
        image_max_side=int(_nested(data, "media", "image_max_side", DEFAULTS["image_max_side"])),
        image_format=str(_nested(data, "media", "image_format", DEFAULTS["image_format"])),
        image_quality=int(_nested(data, "media", "image_quality", DEFAULTS["image_quality"])),
        video_max_height=int(
            _nested(data, "media", "video_max_height", DEFAULTS["video_max_height"])
        ),
        video_crf=int(_nested(data, "media", "video_crf", DEFAULTS["video_crf"])),
        audio_bitrate=str(_nested(data, "media", "audio_bitrate", DEFAULTS["audio_bitrate"])),
        strip_gps=bool(_nested(data, "media", "strip_gps", DEFAULTS["strip_gps"])),
        workers=int(_nested(data, "media", "workers", DEFAULTS["media_workers"])),
        min_interval=legacy_interval,
        min_interval_live=float(
            _nested(data, "media", "min_interval_live", legacy_interval)
        ),
        min_interval_history=float(
            _nested(data, "media", "min_interval_history", DEFAULTS["media_min_interval_history"])
        ),
        max_live_per_minute=int(
            _nested(data, "media", "max_live_per_minute", DEFAULTS["max_live_per_minute"])
        ),
        max_history_per_minute=int(
            _nested(data, "media", "max_history_per_minute", DEFAULTS["max_history_per_minute"])
        ),
        download_timeout=float(
            _nested(data, "media", "download_timeout", DEFAULTS["media_download_timeout"])
        ),
        skip_history_media=bool(
            _nested(data, "media", "skip_history_media", DEFAULTS["skip_history_media"])
        ),
        history_media_max_age_days=int(
            _nested(
                data, "media", "history_media_max_age_days",
                DEFAULTS["history_media_max_age_days"],
            )
        ),
    )
    web = WebConfig(
        host=str(_nested(data, "web", "host", DEFAULTS["host"])),
        port=int(_nested(data, "web", "port", DEFAULTS["port"])),
    )
    chats = ChatsConfig(
        include=[str(x) for x in _nested(data, "chats", "include", DEFAULTS["include"])],
        exclude=[str(x) for x in _nested(data, "chats", "exclude", DEFAULTS["exclude"])],
    )
    mcp = McpConfig(
        host=str(_nested(data, "mcp", "host", DEFAULTS["mcp_host"])),
        port=int(_nested(data, "mcp", "port", DEFAULTS["mcp_port"])),
    )
    env_token = os.environ.get("WPARCHIVE_API_TOKEN", "").strip()
    api = ApiConfig(
        token=env_token or str(_nested(data, "api", "token", DEFAULTS["api_token"])).strip()
    )
    env_tz = os.environ.get("WPARCHIVE_TIMEZONE", "").strip()
    timezone = env_tz or str(_top_level(data, "timezone", DEFAULTS["timezone"])).strip()
    semantic = SemanticConfig(
        enabled=bool(_nested(data, "semantic", "enabled", DEFAULTS["semantic_enabled"])),
        model=str(_nested(data, "semantic", "model", DEFAULTS["semantic_model"])),
        model_path=str(
            _nested(data, "semantic", "model_path", DEFAULTS["semantic_model_path"])
        ),
        llama_server=str(
            _nested(data, "semantic", "llama_server", DEFAULTS["semantic_llama_server"])
        ),
        url=str(_nested(data, "semantic", "url", DEFAULTS["semantic_url"])),
        host=str(_nested(data, "semantic", "host", DEFAULTS["semantic_host"])),
        port=int(_nested(data, "semantic", "port", DEFAULTS["semantic_port"])),
        pooling=str(_nested(data, "semantic", "pooling", DEFAULTS["semantic_pooling"])),
        dimensions=int(
            _nested(data, "semantic", "dimensions", DEFAULTS["semantic_dimensions"])
        ),
        max_chars=int(_nested(data, "semantic", "max_chars", DEFAULTS["semantic_max_chars"])),
        batch_size=int(
            _nested(data, "semantic", "batch_size", DEFAULTS["semantic_batch_size"])
        ),
        threads=int(_nested(data, "semantic", "threads", DEFAULTS["semantic_threads"])),
        timeout=float(_nested(data, "semantic", "timeout", DEFAULTS["semantic_timeout"])),
        min_score=float(
            _nested(data, "semantic", "min_score", DEFAULTS["semantic_min_score"])
        ),
        query_instruction=str(_nested(
            data, "semantic", "query_instruction", DEFAULTS["semantic_query_instruction"]
        )),
    )
    default_extract = ExtractConfig(
        whisper_model="~/.local/share/wparchive/models/ggml-base-q5_1.bin"
    )
    extract = ExtractConfig.from_mapping(data, base=default_extract)
    tasks_section = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
    tasks = TaskConfig(
        timezone=str(tasks_section.get("timezone", timezone or DEFAULTS["timezone"])),
        min_confidence=float(tasks_section.get("min_confidence", DEFAULTS["tasks_min_confidence"])),
        max_title_chars=int(tasks_section.get("max_title_chars", 120)),
        lookback_days=(int(tasks_section["lookback_days"]) if tasks_section.get("lookback_days") is not None else None),
        include_deleted=bool(tasks_section.get("include_deleted", DEFAULTS["tasks_include_deleted"])),
        default_hour=int(tasks_section.get("default_hour", 9)),
    )
    return Config(
        storage=storage,
        media=media,
        web=web,
        chats=chats,
        mcp=mcp,
        api=api,
        semantic=semantic,
        extract=extract,
        tasks=tasks,
        session_db_name=str(_top_level(data, "session_db_name", DEFAULTS["session_db_name"])),
        timezone=timezone or DEFAULTS["timezone"],
        disk_warn_pct=int(_top_level(data, "disk_warn_pct", DEFAULTS["disk_warn_pct"])),
    )


def ensure_dirs(cfg: Config) -> None:
    """Create the storage layout with private permissions (dirs 700)."""
    root = cfg.storage.root
    for sub in (
        root / "db",
        cfg.storage.media_dir,
        cfg.storage.export_dir,
        cfg.storage.backup_dir,
        cfg.storage.session_dir,
        cfg.storage.tmp_dir,
        cfg.storage.semantic_dir,
        cfg.storage.extract_dir,
        cfg.storage.tasks_dir,
    ):
        sub.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:  # existing dirs may be wider than intended
            os.chmod(sub, 0o700)
        except OSError:
            pass
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def chat_allowed(jid: str, chats_cfg: ChatsConfig) -> bool:
    """Apply [chats] include/exclude filters (exact jid match)."""
    if chats_cfg.exclude and jid in chats_cfg.exclude:
        return False
    if chats_cfg.include and jid not in chats_cfg.include:
        return False
    return True
