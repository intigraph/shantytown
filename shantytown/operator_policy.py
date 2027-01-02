"""The deployment's operator naming, for code with no config in hand.

Labels, title prefixes and matchers are read from ``[operator]`` in the
deployment's shantytown.toml (config.OperatorPolicy). Reads are cached per
config file and modification time, so hot paths stay cheap and an edited
config takes effect without a restart.

``[operator]`` is read on its own, not through the whole-file load. A typo in
an unrelated table used to reset the operator to the neutral defaults: the
deployment's needs-/decision- labels and ASK titles stopped classifying as
asks, so haul, the Rule Zero feed and the stranded-work release could hand
operator asks to workers, and vocabulary aliases vanished so legacy blocker
edges stopped holding work back. Those names were literals before, so no typo
elsewhere could flip them; reading the table independently keeps that.

When ``[operator]`` itself cannot be read (the file is not valid TOML, or the
table is invalid), there is no safe default: every accessor raises
``Unreadable``, so gate paths refuse with that error rather than act on
"operator"."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tomllib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import config

_CACHE: dict = {}
QUIPU_REPO = "intigraph/quipu"


def normalize_label(label: str) -> str:
    return label.strip().casefold()


class Unreadable(ValueError):
    """The deployment's [operator] table exists but could not be read."""


def _root(root) -> Path:
    # deployment, not cli: the Stop hook reads this, and importing the CLI
    # module there cost about 150 ms per stop.
    from .deployment import resolve_root
    return Path(resolve_root(root)[0])


def _read(path: Path):
    """(policy, error) from the [operator] table of one file, read alone."""
    from . import config
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = None
    except OSError as exc:
        return None, Unreadable(f"operator policy UNKNOWN: {path} could not be read ({exc})")
    if raw is not None:
        try:
            data = tomllib.loads(raw.decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            return None, Unreadable(f"operator policy UNKNOWN: {path} is not valid TOML ({exc})")
        if "operator" in data:
            table = data["operator"]
            if not isinstance(table, dict):
                return None, Unreadable(f"operator policy UNKNOWN: {path}: [operator] must be a table")
            try:
                return config._operator(path, table, data), None
            except config.ConfigError as exc:
                return None, Unreadable(f"operator policy UNKNOWN: {exc}")
    # No local [operator]: a graph-sourced config may still declare one, and
    # only the whole-file load projects it. Absent everything, the defaults.
    if os.environ.get("SHANTY_CONFIG_ENTITY"):
        try:
            return config.load(path.parent).operator, None
        except config.ConfigError as exc:
            return None, Unreadable(
                f"operator policy UNKNOWN: graph-sourced config could not be loaded ({exc})")
    return config.OperatorPolicy(), None


def _load(root):
    from . import config
    path = config.config_path(_root(root))
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    key = (str(path), stamp)
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = _read(path)
    return _CACHE[key]


def current(root=None) -> config.OperatorPolicy:
    """The policy, or Unreadable when [operator] could not be read."""
    policy, error = _load(root)
    if error is not None:
        raise error if isinstance(error, Unreadable) else Unreadable(str(error))
    return policy


_RECEIPT_CACHE: dict = {}


def receipt_labels(root=None) -> frozenset:
    """``[haul] receipt_labels``, normalized, for the feed predicates.

    An unreadable config answers with no labels and says so, unlike
    ``current()``: refusing here would raise out of the stalled-lead sweep and
    silence its notice, while an unfiltered receipt is only a surplus item."""
    from . import config
    path = config.config_path(_root(root))
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    key = (str(path), stamp)
    if key not in _RECEIPT_CACHE:
        cfg, error = config.load_or_default(path.parent)
        if error:
            print(f"haul: receipt labels may be incomplete, receipts can count as work ({error})",
                  file=sys.stderr)
        _RECEIPT_CACHE.clear()
        _RECEIPT_CACHE[key] = frozenset(normalize_label(v) for v in cfg.haul_receipt_labels)
    return _RECEIPT_CACHE[key]


def checked(root=None) -> config.OperatorPolicy:
    """Kept for callers written before every accessor refused alike."""
    return current(root)
