"""The deployment's operator naming, for code with no config in hand.

Labels, title prefixes and matchers are read from ``[operator]`` in the
deployment's shantytown.toml (config.OperatorPolicy). Reads are cached per
config file and modification time, so hot paths stay cheap and an edited
config takes effect without a restart. An unreadable config falls back to the
neutral defaults, the same contract as config.load_or_default; a caller that
must not act on defaults uses ``checked`` instead."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import config

_CACHE: dict = {}


class Unreadable(ValueError):
    """The deployment's config exists but could not be loaded."""


def _load(root):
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
        cfg, error = config.load_or_default(Path(root))
        _CACHE[key] = (cfg.operator, error)
    return _CACHE[key]


def current(root=None) -> config.OperatorPolicy:
    return _load(root)[0]


def checked(root=None) -> config.OperatorPolicy:
    """The policy, or Unreadable when the config failed to load.

    Defaults are safe for display and matching, not for a gate: a deployment
    whose aliases point a renamed repository at a protected one would lose that
    protection silently while its config is broken."""
    policy, error = _load(root)
    if error is not None:
        raise Unreadable("operator policy UNKNOWN: deployment config could not be loaded")
    return policy
