"""Read-only admission for selecting a drained message-graph inbox.

Nonempty cohorts require the full migration and inverse rehearsal. This command
never migrates, closes, acknowledges or changes configuration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from urllib.parse import quote

from . import seeds_plate as sp

ACTIVE = ("open", "hooked", "in_progress", "blocked", "deferred")


def inspect(proof, control: str, *, query=None):
    query = sp._query if query is None else query
    if not proof.quipu_url or not proof.graph or not control:
        raise ValueError("drain admission requires a proven remote graph and a retained control ID")
    subject = sp._iri(sp.SEEDS + "item/" + quote(control, safe=""))
    positive = query(proof, f'SELECT ?title WHERE {{ GRAPH {sp._iri(proof.graph)} {{ '
                     f'{subject} <{sp.SEEDS}ontology/status> "closed" ; '
                     f'<{sp.SCHEMA}name> ?title . '
                     f'FILTER(REGEX(STR(?title), {sp.MESSAGE_PATTERN})) }} }} LIMIT 2', 10)
    if len(positive["rows"]) != 1:
        raise ValueError("retained closed legacy control is UNKNOWN")
    probes = []
    for graph in (proof.graph, proof.graph + "#seeds-ephemeral"):
        for status in ACTIVE:
            rows = query(proof, f'SELECT ?item WHERE {{ GRAPH {sp._iri(graph)} {{ '
                         f'?item <{sp.SEEDS}ontology/status> {json.dumps(status)} ; '
                         f'<{sp.SCHEMA}name> ?title . '
                         f'FILTER(REGEX(STR(?title), {sp.MESSAGE_PATTERN})) }} }} LIMIT 1', 10)["rows"]
            if rows:
                raise ValueError("active legacy inbox cohort is nonempty; migration required")
            probes.append({"graph": graph, "status": status, "active_legacy": 0})
    return {"active_legacy": 0, "positive_control": control, "probes": probes,
            "canonical_export_sha256": hashlib.sha256(b"").hexdigest(),
            "recipient_counts": {}, "migration_writes": 0}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--control", required=True, help="exact retained closed inbox seed ID")
    args = parser.parse_args(argv)
    from .config import load_or_default
    from .deployment import command_environment, deployment_default
    from .sd import br_like_tracker
    cfg, error = load_or_default(args.root)
    if error or cfg.inbox_store != "message-graph":
        parser.exit(1, "drain admission requires a valid message-graph configuration\n")
    try:
        with command_environment(args.root):
            tracker = br_like_tracker(lambda key: deployment_default(args.root, key), "seeds")
            report = inspect(tracker.prove_store(), args.control)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        parser.exit(1, "legacy drain UNKNOWN or nonempty; configuration unchanged\n")
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
