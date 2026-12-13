"""Labels and markers that name the operator, built from configuration.

Labels such as `needs-<operator>` and `<operator>-directive`, and the
`<Operator> ruling:` marker, used to be literals naming one deployment's
operator. Every other install then shipped a stranger's name, and could not
mark its own operator's asks at all: `needs-ada` on a fresh install was an
ordinary label, so an item waiting on its human was served to agents.

The handles now come from `[inbox] operators` in shantytown.toml, the same
names that already guard `[from <operator>]` signatures. The neutral handle
`operator` is always present, so an install that configures nobody still has
one spelling for each label, and a configured name only adds spellings.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

GENERIC = "operator"


def handles(root=None) -> tuple[str, ...]:
    """`operator`, then each configured operator name, lower-cased, deduplicated.

    Any failure to locate or read the configuration answers the generic handle
    alone: these labels feed ranking and visibility reads that must not die on
    a config error, and the stop hook already reports a broken config loudly.
    """
    try:
        from .config import config_path
        from .deployment import resolve_root
        resolved = Path(root) if root is not None else resolve_root()[0]
        path = config_path(resolved)
        stamp = path.stat().st_mtime_ns if path.is_file() else None
    except (OSError, ValueError):
        return (GENERIC,)
    # Keyed on the file's mtime: ranking asks once per item, and re-parsing the
    # TOML per item turned a board read into thousands of file loads.
    return _handles(str(resolved), stamp)


@lru_cache(maxsize=32)
def _handles(root: str, stamp) -> tuple[str, ...]:
    names = [GENERIC]
    if stamp is not None:
        from .config import load_or_default
        cfg, _ = load_or_default(Path(root))
        names += [n.strip().lower() for n in cfg.inbox_operators]
    return tuple(dict.fromkeys(n for n in names if n))


def needs_labels(root=None) -> frozenset[str]:
    """`needs-<handle>`: the item waits on the operator."""
    return frozenset(f"needs-{h}" for h in handles(root))


def blocked_needs_labels(root=None) -> frozenset[str]:
    """`blocked:needs-<handle>`: a blocker that is the operator."""
    return frozenset(f"blocked:needs-{h}" for h in handles(root))


def decision_labels(root=None) -> frozenset[str]:
    """`decision-<handle>` and `needs-<handle>-decision`: an open operator decision."""
    hs = handles(root)
    return frozenset({f"decision-{h}" for h in hs} | {f"needs-{h}-decision" for h in hs})


def directive_labels(root=None) -> frozenset[str]:
    """`<handle>-directive`: the work carries a direct operator directive."""
    return frozenset(f"{h}-directive" for h in handles(root))


def ask_title_prefixes(root=None) -> tuple[str, ...]:
    """Lower-cased `ask <handle>` title openings that make an item an ASK."""
    return tuple(f"ask {h}" for h in handles(root))


def ruling_marker(root=None) -> re.Pattern:
    """`[from <h>] <H> ruling: ...` / `<H> decided: ...` as a fullmatch pattern;
    group 1 is the choice."""
    names = "|".join(re.escape(h) for h in handles(root))
    return re.compile(rf'^(?:\[from (?:{names})\]\s*)?(?:{names})\s+(?:ruling|decided)\s*:'
                      rf'\s*(\S[^\n]{{5,999}})$', re.I)


def person(root=None) -> str:
    """The `person-<name>` entity a recorded operator decision is attributed to:
    the first configured operator, or the generic handle when none is."""
    hs = handles(root)
    return f"person-{hs[1] if len(hs) > 1 else hs[0]}"
