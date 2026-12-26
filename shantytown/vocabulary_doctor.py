"""Doctor leg: stored blocker edges that no reader honours.

Earlier namespaces are read only when ``[operator] vocabulary_aliases`` lists
them. When the read of one such namespace was removed without the alias being
configured, every blocker edge spelled in it silently stopped holding work back,
and the ready view grew from 195 to 333 items with nothing saying why. A
missing alias looks exactly like "no blockers", so this leg asks the store which
``blockedOn`` spellings it actually holds and fails on any that no read covers.
"""
from __future__ import annotations

import re

from . import operator_policy, seeds_plate

OK, ACTIONABLE, CANNOT_TELL = 0, 1, 2
MAX_PREDICATES = 64
MAX_HANDLES = 256
TITLE = "STORED BLOCKER VOCABULARY"
NAMING_TITLE = "STORED OPERATOR NAMING"


def _branches(proof, pattern: str) -> str:
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    return " UNION ".join(
        f"{{ GRAPH {seeds_plate._iri(graph)} {{ {pattern} }} }}" for graph in graphs)


def stored_blocked_on(proof, *, timeout: int = 30) -> set[str]:
    """Distinct ``blockedOn`` predicate spellings in the tracker's graphs."""
    branches = _branches(proof, "?s ?p ?o")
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


def unconfigured(stored, root=None) -> list[str]:
    """Stored spellings that neither the canonical edge nor an alias reads."""
    read = set(seeds_plate.blocked_on(root))
    return sorted(set(stored) - read)


def check(prove, *, read=stored_blocked_on, root=None) -> tuple[int, str]:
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
        missing = unconfigured(read(proof), root)
    except Exception as exc:  # noqa: BLE001
        return CANNOT_TELL, (f"\n  {TITLE}\n  ? stored blockedOn spellings UNKNOWN "
                             f"({type(exc).__name__}); blocked work may be counted ready")
    if not missing:
        return OK, f"\n  {TITLE}\n  ✓ every stored blockedOn spelling is read"
    lines = [f"\n  {TITLE}",
             f"  ! {len(missing)} stored blockedOn spelling(s) are read by nothing, "
             "so those blockers do not hold work back:"]
    lines += [f"      {iri}" for iri in missing]
    lines.append("    If the [operator] table is missing, add it to shantytown.toml.")
    lines.append("    fix: add each namespace to [operator] vocabulary_aliases in shantytown.toml")
    return ACTIONABLE, "\n".join(lines)


# ---------------------------------------------------------------------------
# Operator naming. The operator's handle used to be a literal in source; it is
# now [operator] name. A deployment that upgrades without setting it, or sets a
# different handle from the one its stored items use, silently stops
# classifying those items as operator asks: needs-/decision-<old> labels and
# "ASK <old>" titles no longer keep them off workers' hauls, <old>-directive
# items drop out of directive ranking, and <old>_quote notes no longer feed the
# gate backstop. Like a missing vocabulary alias, nothing else says so.

KINDS = ("label", "title", "notes")
_LABEL = re.compile(r"(?:blocked:)?(?:needs-(?P<needs>[a-z0-9-]+)|decision-(?P<decision>[a-z0-9-]+)"
                    r"|(?P<directive>[a-z0-9-]+)-directive)")
# Labels the code itself gives a needs-/decision- meaning that is not a handle.
_GENERIC = frozenset({"decision", "authority", "needed", "hold", "lists"})


def _operator_patterns():
    schema, notes = seeds_plate.SCHEMA, seeds_plate.SEEDS + "ontology/notes"
    # ASK classification uses a title prefix, with no required colon.
    ask = r"^\\s*ASK\\s+([A-Za-z][A-Za-z0-9-]*)"
    return {
        "label": ("LCASE(STR(?v))", f"?s <{schema}keywords> ?v",
                  'REGEX(STR(?v), "^(blocked:)?(needs|decision)-[A-Za-z0-9-]+$|^[A-Za-z0-9-]+-directive$", "i")'),
        "title": (f'LCASE(REPLACE(STR(?v), "{ask}[\\\\s\\\\S]*$", "$1", "i"))',
                  f"?s <{schema}name> ?v", f'REGEX(STR(?v), "{ask}", "i")'),
        # The leading space gives the greedy prefix a non-word character to
        # stop on when the field starts the note.
        "notes": ('LCASE(REPLACE(CONCAT(" ", STR(?v)), '
                  '"^[\\\\s\\\\S]*[^A-Za-z0-9_]([A-Za-z][A-Za-z0-9_]*)_quote\\\\s*:[\\\\s\\\\S]*$", "$1"))',
                  f"?s <{notes}> ?v", 'REGEX(STR(?v), "[A-Za-z0-9_]_quote\\\\s*:")'),
    }


def stored_operator_handles(proof, *, timeout: int = 30) -> dict[str, set[str]]:
    """{kind: distinct stored spellings} that name an operator handle.

    label: needs-/decision-/-directive labels; title: the handle of "ASK <h>"
    titles; notes: the field prefix of "<p>_quote:" note lines."""
    found: dict[str, set[str]] = {}
    for kind, (value, pattern, keep) in _operator_patterns().items():
        query = (f"SELECT DISTINCT ({value} AS ?value) WHERE {{ {{ {_branches(proof, pattern)} }} "
                 f"FILTER({keep}) }} LIMIT {MAX_HANDLES + 1}")
        rows = seeds_plate._query(proof, query, timeout)["rows"]
        if len(rows) > MAX_HANDLES:
            raise ValueError("operator naming budget reached")
        found[kind] = set()
        for row in rows:
            text = row.get("value") if isinstance(row, dict) else None
            if not isinstance(text, str) or not text:
                raise ValueError("invalid operator naming row")
            found[kind].add(text)
    return found


def _label_handle(label: str) -> str | None:
    match = _LABEL.fullmatch(label.lower())
    if match is None:
        return None
    if match["needs"] is not None:
        handle = match["needs"]
        return handle.removesuffix("-decision") if handle.endswith("-decision") else handle
    return match["decision"] if match["decision"] is not None else match["directive"]


def stale_naming(stored, policy) -> list[str]:
    """Stored spellings whose handle is not the configured operator's."""
    ignored = _GENERIC | set(policy.ignore_handles) | set(policy.handles)
    out = []
    for label in sorted(stored.get("label", ())):
        handle = _label_handle(label)
        if handle and handle not in ignored:
            out.append(f"label {label}")
    for handle in sorted(stored.get("title", ())):
        if handle not in ignored:
            out.append(f'title "ASK {handle}"')
    for prefix in sorted(stored.get("notes", ())):
        if prefix not in policy.notes_prefixes and prefix not in ignored:
            out.append(f"note field {prefix}_quote")
    return out


def check_naming(prove, *, read=stored_operator_handles, root=None) -> tuple[int, str]:
    """Return (exit code, rendered block); never raises."""
    try:
        policy = operator_policy.current(root)
    except operator_policy.Unreadable as exc:
        return CANNOT_TELL, f"\n  {NAMING_TITLE}\n  ? {exc}"
    try:
        proof = prove()
    except Exception as exc:  # noqa: BLE001 — doctor reports, it does not crash
        return CANNOT_TELL, f"\n  {NAMING_TITLE}\n  ? tracker store unreadable ({type(exc).__name__})"
    if proof is None:
        return OK, f"\n  {NAMING_TITLE}\n  - no graph-backed tracker; nothing to check"
    try:
        stale = stale_naming(read(proof), policy)
    except Exception as exc:  # noqa: BLE001
        return CANNOT_TELL, (f"\n  {NAMING_TITLE}\n  ? stored operator labels, titles and notes UNKNOWN "
                             f"({type(exc).__name__}); operator asks may be handed to workers")
    if not stale:
        return OK, f'\n  {NAMING_TITLE}\n  ✓ stored asks and directives use [operator] name "{policy.name}"'
    lines = [f"\n  {NAMING_TITLE}",
             f"  ! {len(stale)} stored spelling(s) name a handle other than [operator] "
             f'name "{policy.name}" / notes "{policy.notes}", so those items are not read '
             "as operator asks or directives:"]
    lines += [f"      {entry}" for entry in stale]
    lines.append("    If the [operator] table is missing, add it to shantytown.toml.")
    lines.append("    fix: set [operator] name / notes_prefix in shantytown.toml to the handle "
                 "these items use, or add it to [operator] handle_aliases when it is the "
                 "same operator; list a handle that is not the operator in "
                 "[operator] ignore_handles")
    return ACTIONABLE, "\n".join(lines)


def tracker_proof(root):
    from .feed_check import _br_tracker
    tracker = _br_tracker(root, None)
    if tracker is None or not callable(getattr(tracker, "prove_store", None)):
        return None
    return tracker.prove_store()
