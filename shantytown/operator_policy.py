"""The deployment's operator naming, for code with no config in hand (aegis-srgm).

Labels, title prefixes and matchers are read from ``[operator]`` in the
deployment's shantytown.toml (config.OperatorPolicy). Reads are cached per
config file and modification time, so hot paths stay cheap and an edited
config takes effect without a restart. An unreadable config falls back to the
neutral defaults, the same contract as config.load_or_default."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import config

_CACHE: dict = {}


def current(root=None) -> config.OperatorPolicy:
    # Config imports file helpers that also classify operator asks.
    from . import config
    if root is None:
        from .cli import _default_root
        root = _default_root()
    path = config.config_path(Path(root))
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    key = (str(path), stamp)
    if key not in _CACHE:
        _CACHE.clear()
        cfg, _error = config.load_or_default(Path(root))
        _CACHE[key] = cfg.operator
    return _CACHE[key]
