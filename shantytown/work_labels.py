"""Label changes on one item and repository coverage of a saved sample."""
from __future__ import annotations

import json

from .priority_advisory import priority


def _labels(values):
    if not isinstance(values, (list, tuple)) or any(
            not isinstance(v, str) or not v.strip() or v != v.strip() for v in values):
        raise ValueError("expected a list of nonempty labels")
    return set(values)


def _repo_state(labels):
    repos = {v for v in labels if v.startswith("repo:")}
    invalid = any(v == "repo:" or any(c.isspace() for c in v) for v in repos)
    if invalid or len(repos) > 1 or (repos and "no-repo" in labels):
        return "conflict"
    if repos:
        return "mapped"
    return "exempt" if "no-repo" in labels else "unclassified"


def change(current, add, remove):
    old, add, remove = _labels(current), _labels(add), _labels(remove)
    if add & remove:
        raise ValueError("cannot add and remove the same label")
    if any("," in v or any(ord(c) < 32 for c in v) for v in add | remove):
        raise ValueError("supply one label per flag")
    new = (old - remove) | add
    if _repo_state(new) == "conflict":
        raise ValueError("conflicting or malformed repository labels")
    return tuple(v for v in current if v in new) + tuple(sorted(new - old))


def repo_label_counts(rows):
    """Count the supplied sample only. Missing includes explicit exemptions."""
    if not isinstance(rows, list) or len(rows) > 1000:
        raise ValueError("expected a JSON list of at most 1000 items")
    seen, conflicts = set(), []
    exempt = unclassified = urgent = missing = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError("missing item identity")
        ident = row["id"]
        if ident in seen or priority(row) not in range(5):
            raise ValueError("duplicate item or unknown priority")
        seen.add(ident)
        labels = _labels(row.get("labels"))
        state = _repo_state(labels)
        missing += not any(v.startswith("repo:") and v[5:].strip() for v in labels)
        if state == "conflict":
            conflicts.append(ident)
        elif state == "exempt":
            exempt += 1
        elif state == "unclassified":
            unclassified += 1
            urgent += priority(row) <= 1
    return dict(total=len(rows), missing=missing, exempt=exempt, unclassified=unclassified,
                urgent_unclassified=urgent, conflicts=sorted(conflicts))


def saved_counts(path):
    limit = 16 * 1024 * 1024
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("repository label sample exceeds 16 MiB")
    payload = json.loads(data)
    if isinstance(payload, dict):
        return repo_label_counts(payload.get("issues"))
    return repo_label_counts(payload)
