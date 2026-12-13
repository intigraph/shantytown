"""Bounded operator-link evidence, with ancestry resolved in memory.

# arming: library; ranking notices consume this without graph ancestry joins.
An unavailable link index means UNKNOWN, never a negative directive claim.
"""
from __future__ import annotations

import json
import re
from urllib.parse import unquote

MAX_LINKS = 4096
MAX_BYTES = 512 * 1024
QUECHUA = "https://w3id.org/intigraph/quechua/ns#"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


class Links(dict):
    def __init__(self):
        super().__init__()
        self.parents = {}


def _labels(labels=None):
    """`<operator>-directive` spellings, sorted so a query is reproducible."""
    if labels is None:
        from .operator_labels import directive_labels
        labels = directive_labels()
    return sorted(labels)


def link_query(onto, graph=None, labels=None):
    from .seeds_plate import _iri
    labels = _labels(labels)
    branches = []
    for kind in (onto + "Directive", QUECHUA + "Directive", "https://scbrown.github.io/quechua/ns#Directive"):
        for relation in (onto + "trackedBy", QUECHUA + "trackedBy", QUECHUA + "aboutWorkItem"):
            branches.append(f"{{ ?d a {_iri(kind)} ; {_iri(relation)} ?t . }}")
    prefixes = [onto + label + '-' for label in labels] + [onto + 'om-']
    direct = ("{ { " + " UNION ".join(branches) + " } FILTER("
              + " || ".join(f"STRSTARTS(STR(?d), {json.dumps(p)})" for p in prefixes) + ") }")
    keywords = " ".join(json.dumps(label) for label in labels)
    branches = [direct]
    if graph is not None:
        ephemeral = graph + '#seeds-ephemeral'
        for current in (graph, ephemeral):
            shadow = (f"FILTER NOT EXISTS {{ GRAPH {_iri(ephemeral)} {{ ?t a <https://schema.org/Action> }} }} "
                      if current == graph else '')
            branches.append(f'{{ VALUES ?keyword {{ {keywords} }} '
                            f'GRAPH {_iri(current)} {{ ?t <https://schema.org/keywords> ?keyword }} '
                            + shadow + 'BIND(CONCAT("label:", ?keyword) AS ?d) }')
            branches.append(f'{{ GRAPH {_iri(current)} {{ ?child <https://schema.org/isPartOf> ?t }} '
                            + shadow.replace('?t ', '?child ')
                            + 'BIND(CONCAT("parent:", STR(?child)) AS ?d) }')
    return ("SELECT DISTINCT (STR(?d) AS ?directive) (STR(?t) AS ?target) WHERE { "
            + " UNION ".join(branches) + f" }} LIMIT {MAX_LINKS + 1}")


def read_links(root, *, proof=None):
    from ._deadline_http import post
    from .quipu import resolve_onto, resolve_server
    from .query_identity import declared_query_identity, read_headers
    onto = resolve_onto(root=root)
    from .operator_labels import directive_labels
    labels = _labels(directive_labels(root))
    with declared_query_identity("st-directive-links", operation="directive-links"):
        raw = post((proof.quipu_url if proof else resolve_server(root=root)) + "/query",
                   json.dumps({"query": link_query(onto, proof.graph if proof else None, labels)}),
                   {"Content-Type": "application/json", "X-Quipu-Client": "st", **read_headers()},
                   timeout=2, max_bytes=MAX_BYTES)
    result = json.loads(raw)
    rows = result.get("rows") if isinstance(result, dict) else None
    if (not isinstance(result, dict) or result.get("error") or result.get("truncated") is not False
            or not isinstance(rows, list) or type(result.get("count")) is not int
            or result["count"] != len(rows) or len(rows) > MAX_LINKS):
        raise ValueError("directive links completeness UNKNOWN")
    links = Links()
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("directive", "target")):
            raise ValueError("directive link shape UNKNOWN")
        directive, target = row["directive"], row["target"]
        parent = directive.removeprefix('parent:') if directive.startswith('parent:') else None
        if parent is not None:
            child = next((unquote(parent[len(prefix):]) for prefix in (onto, 'https://seeds.local/item/')
                          if parent.startswith(prefix)), None)
            if not child or not ID.fullmatch(child):
                raise ValueError('directive parent identity UNKNOWN')
            key = None
        elif directive.startswith('label:') and directive.removeprefix('label:') in labels:
            key = directive
        elif directive.startswith(onto) and directive[len(onto):].startswith(
                (*(label + '-' for label in labels), 'om-')):
            key = directive[len(onto):]
        else:
            continue
        ident = None
        for prefix in (onto, "https://seeds.local/item/"):
            if target.startswith(prefix):
                ident = unquote(target[len(prefix):])
                break
        if ident and ID.fullmatch(ident):
            if parent is not None:
                links.parents.setdefault(child, set()).add(ident)
            else:
                links.setdefault(ident, set()).add(key)
    return links


def annotate(rows, links):
    """Copy rows; never let persisted/stale derived flags supply evidence.

    links=None preserves UNKNOWN, while an empty complete index proves no RDF
    links. Labels remain independent positive evidence even during an outage.
    """
    by_id = {r['id']: r for r in rows}
    directive_labels = _labels()
    result = []
    for row in rows:
        ident = row['id']
        pending, seen, found = [ident], set(), set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            if len(seen) >= 128:
                found = None
                break
            seen.add(current)
            if links is not None:
                found.update(f"{key}" + (f" via {current}" if current != ident else "")
                             for key in links.get(current, ()))
            if links is not None:
                pending.extend(getattr(links, 'parents', {}).get(current, ()))
            parent_row = by_id.get(current, {})
            labels = parent_row.get('labels') or []
            if isinstance(labels, str):
                labels = labels.split(',')
            found.update(f'label:{label}' + (f' via {current}' if current != ident else '')
                         for label in directive_labels if label in labels)
            # Explicit parent metadata and canonical dotted IDs are both links.
            parent = parent_row.get('parent_id') or parent_row.get('parent')
            if isinstance(parent, str) and ID.fullmatch(parent):
                pending.append(parent)
            for dependency in parent_row.get('dependencies') or []:
                if isinstance(dependency, dict) and dependency.get('type') == 'parent-child':
                    parent = dependency.get('depends_on_id')
                    if isinstance(parent, str) and ID.fullmatch(parent):
                        pending.append(parent)
            if '.' in current:
                pending.append(current.rsplit('.', 1)[0])
        evidence = sorted(found) if found else (None if links is None or found is None else [])
        result.append({**row, 'directive_links': evidence})
    return result


def load(root, rows, *, reader=None, log=lambda text: None):
    try:
        if reader is None and root is not None:
            from .feed_check import _br_tracker
            tracker = _br_tracker(root, None)
            proof = tracker.prove_store() if callable(getattr(tracker, 'prove_store', None)) else None
            links = read_links(root, proof=proof)
        else:
            links = (reader or read_links)(root)
    except Exception as exc:
        log(f"directive links UNKNOWN ({type(exc).__name__}); no derived rank boost")
        links = None
    marked = annotate(rows, links)
    from decimal import Decimal
    from .protocols import rank_order
    try:
        ranks = []
        for row in rows:
            if row.get('lane') == 'later' and row.get('rank') is not None:
                ranks.append(rank_order(row['rank'])[1])
        suggested = format(min(ranks, default=Decimal(1)) - 1, 'f')
        rank_order(suggested)
    except (ValueError, ArithmeticError):
        suggested = None
    return [{**row, '_suggested_later_rank': suggested} for row in marked]


def action(row):
    """A concrete lane command; ranking is an operator action, never a write here."""
    ident = row['id']
    links = row.get('directive_links')
    if links:
        lane = ('now' if row.get('status') == 'in_progress' else 'next') if row.get('priority') == 0 else 'later'
        command = f"st work item update {ident} --lane {lane}"
        if lane == 'later':
            rank = row.get('_suggested_later_rank')
            command += f" --rank {rank}" if rank is not None else '; inspect Later ranks and rank at the top'
        return command
    if links is None:
        return f"inspect directive linkage for {ident}; then set a board lane"
    return f"st work item update {ident} --lane later; or close with reason if off-milestone"


def details(row):
    links = row.get('directive_links')
    directive = 'YES: ' + ', '.join(links) if links else 'UNKNOWN' if links is None else 'NO'
    labels = row.get('labels') or []
    if isinstance(labels, str):
        labels = labels.split(',')
    teams = ', '.join(sorted(x for x in labels if x.startswith('lane:'))) or 'none'
    return f"directive {directive}; board lane {row.get('lane') or 'none'}; team {teams}\n    → {action(row)}"
