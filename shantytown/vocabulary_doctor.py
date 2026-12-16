"""Doctor leg: stored blocker edges that no reader honours.

Earlier namespaces are read only when ``[operator] vocabulary_aliases`` lists
them. When the read of one such namespace was removed without the alias being
configured, every blocker edge spelled in it silently stopped holding work back,
and the ready view grew from 195 to 333 items with nothing saying why. A
missing alias looks exactly like "no blockers", so this leg asks the store which
``blockedOn`` spellings it actually holds and fails on any that no read covers.
"""
from __future__ import annotations

from . import seeds_plate

OK, ACTIONABLE, CANNOT_TELL = 0, 1, 2
MAX_PREDICATES = 64
TITLE = "STORED BLOCKER VOCABULARY"


def stored_blocked_on(proof, *, timeout: int = 30) -> set[str]:
    """Distinct ``blockedOn`` predicate spellings in the tracker's graphs."""
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    branches = " UNION ".join(
        f"{{ GRAPH {seeds_plate._iri(graph)} {{ ?s ?p ?o }} }}" for graph in graphs)
    query = ("SELECT DISTINCT (STR(?p) AS ?predicate) WHERE { { " + branches + " } "
             'FILTER(STRENDS(STR(?p), "blockedOn")) } '
             f"LIMIT {MAX_PREDICATES + 1}")
    rows = seeds_plate._query(proof, query, timeout)["rows"]
    if len(rows) > MAX_PREDICATES:
        raise ValueError("blocker vocabulary budget reached")
    found = set()
    for row in rows:
        value = row.get("predicate") if isinstance(row, dict) else None
        if not isinstance(value, str) or not value:
            raise ValueError("invalid blocker predicate row")
        found.add(value)
    return found


def unconfigured(stored) -> list[str]:
    """Stored spellings that neither the canonical edge nor an alias reads."""
    read = set(seeds_plate.blocked_on())
    return sorted(set(stored) - read)


def check(prove, *, read=stored_blocked_on) -> tuple[int, str]:
    """Return (exit code, rendered block); never raises.

    ``prove`` returns the tracker's store proof, or None for a deployment that
    is not on a graph-backed tracker (nothing to check)."""
    try:
        proof = prove()
    except Exception as exc:  # noqa: BLE001 — doctor reports, it does not crash
        return CANNOT_TELL, f"\n  {TITLE}\n  ? tracker store unreadable ({type(exc).__name__})"
    if proof is None:
        return OK, f"\n  {TITLE}\n  - no graph-backed tracker; nothing to check"
    try:
        missing = unconfigured(read(proof))
    except Exception as exc:  # noqa: BLE001
        return CANNOT_TELL, (f"\n  {TITLE}\n  ? stored blockedOn spellings UNKNOWN "
                             f"({type(exc).__name__}); blocked work may be counted ready")
    if not missing:
        return OK, f"\n  {TITLE}\n  ✓ every stored blockedOn spelling is read"
    lines = [f"\n  {TITLE}",
             f"  ! {len(missing)} stored blockedOn spelling(s) are read by nothing, "
             "so those blockers do not hold work back:"]
    lines += [f"      {iri}" for iri in missing]
    lines.append("    fix: add each namespace to [operator] vocabulary_aliases in shantytown.toml")
    return ACTIONABLE, "\n".join(lines)


def tracker_proof(root):
    from .feed_check import _br_tracker
    tracker = _br_tracker(root, None)
    if tracker is None or not callable(getattr(tracker, "prove_store", None)):
        return None
    return tracker.prove_store()
