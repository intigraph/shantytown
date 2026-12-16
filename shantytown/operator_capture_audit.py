"""Read-only correction proposals for historical operator capture records.

# arming: agent-invoked; the administrator reviews output before governed extraction.
No network or spool writes are performed by this module.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re

from . import operator_capture as oc


def audit(root, *, ontology: str, graph: str) -> dict:
    """Emit exact conditional corrections; preserve text and unrelated graph facts."""
    for iri in (ontology,) + (() if graph == "ROOT" else (graph,)):
        if not re.fullmatch(r"https?://[^\s<>\"{}|^`\\]+", iri):
            raise oc.CaptureRefused("ontology and graph must be absolute HTTP(S) IRIs")
    if not oc.spool_dir(root).is_dir():
        raise oc.CaptureRefused("spool unavailable; reclassification UNKNOWN")
    unreadable = []
    found = oc.records(root, unreadable)
    if unreadable:
        raise oc.CaptureRefused("unreadable spool records; reclassification UNKNOWN")
    rows = []
    updates = []
    for record in found:
        reason = oc.machine_notice_reason(record.text)
        if (not reason or record.channel != "pane-prompt" or record.directive
                or record.tracked_by or (record.source_kind == oc.MACHINE_KIND
                                         and "message" not in record.written)):
            continue
        # Validate keys before using them as graph identifiers, including records
        # read directly from JSON rather than through load().
        oc.resolve(root, record.key)
        rows.append({"record_id": record.key, "current_type": "OperatorMessage",
                     "current_source_kind": record.source_kind,
                     "new_type": oc.MACHINE_KIND, "reason": reason,
                     "message_write_receipt": "message" in record.written})
        subject = f"<{ontology}{record.key}>"
        kind = f"<{ontology}sourceKind>"
        operator = f"<{ontology}OperatorMessage>"
        scope = "" if graph == "ROOT" else f"GRAPH <{graph}> {{ "
        end_scope = "" if graph == "ROOT" else " }"
        updates.append(
            f'DELETE {{ {scope}{subject} a {operator} ; {kind} ?old .{end_scope} }}\n'
            f'INSERT {{ {scope}{subject} {kind} "machine-notice" .{end_scope} }}\n'
            f'WHERE {{ {scope}{subject} a {operator} ; {kind} ?old .\n'
            'FILTER (?old IN ("operator-verbatim", "operator-claimed"))\n'
            f'FILTER NOT EXISTS {{ {subject} a <{oc.QUECHUA}Directive> }}\n'
            f'FILTER NOT EXISTS {{ {subject} <{oc.QUECHUA}aboutWorkItem> ?item }}'
            f'{end_scope} }}')
    return {"dry_run": True, "records": rows,
            "counts_by_reason": dict(sorted(Counter(r["reason"] for r in rows).items())),
            "governed_write_proposal": {"format": "application/sparql-update",
                                        "payload": ";\n".join(updates)}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--ontology", required=True)
    parser.add_argument("--graph", required=True, help="target graph IRI or ROOT")
    args = parser.parse_args(argv)
    try:
        result = audit(args.root, ontology=args.ontology, graph=args.graph)
    except (oc.CaptureRefused, OSError) as exc:
        parser.exit(2, f"refused: {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
