"""The deployment's operator naming, for code with no config in hand.

Labels, title prefixes and matchers are read from ``[operator]`` in the
deployment's shantytown.toml (config.OperatorPolicy). Reads are cached per
config file and modification time, so hot paths stay cheap and an edited
config takes effect without a restart. Unless strict reads are requested, an unreadable config falls back to the
neutral defaults, the same contract as config.load_or_default."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from . import config


@lru_cache(maxsize=1)
def _load(root: Path, stamp: tuple[int, int] | None) -> config.OperatorPolicy:
    cfg, _error = config.load_or_default(root)
    return cfg.operator


def current(root=None, *, strict=False) -> config.OperatorPolicy:
    if root is None:
        from .cli import _default_root
        root = _default_root()
    root = Path(root).absolute()
    if strict:
        # A cached fallback cannot prove which repositories or labels are protected.
        cfg, error = config.load_or_default(root)
        if error is not None:
            raise config.ConfigError(error)
        return cfg.operator
    try:
        # An atomic replacement can preserve the previous file's mtime.
        stat = config.config_path(root).stat()
        stamp = (stat.st_ino, stat.st_mtime_ns)
    except OSError:
        stamp = None
    return _load(root, stamp)
