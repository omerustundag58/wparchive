from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wparchive.config import (  # noqa: E402
    ChatsConfig,
    Config,
    MediaConfig,
    StorageConfig,
    WebConfig,
    ensure_dirs,
)
from wparchive.store import Store  # noqa: E402


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    c = Config(
        storage=StorageConfig(root=tmp_path / "root"),
        media=MediaConfig(),
        web=WebConfig(),
        chats=ChatsConfig(),
    )
    ensure_dirs(c)
    return c


@pytest.fixture()
def store(cfg: Config):
    s = Store(cfg.storage.db_path)
    yield s
    s.close()
