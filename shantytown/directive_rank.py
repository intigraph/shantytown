"""Bounded operator-link evidence, with ancestry resolved in memory.

# arming: library; ranking notices consume this without graph ancestry joins.
An unavailable link index means UNKNOWN, never a negative directive claim.
"""
from __future__ import annotations

from . import operator_policy, seeds_reader
import json
import re
from urllib.parse import unquote

MAX_LINKS = 4096
MAX_BYTES = 512 * 1024
# A 2 s deadline cancelled this read (HTTP 499) on about 1.7% of calls while
# the server, under store IO pressure, still finished the same query in ~4 s.
# Each cancellation drops every row's RDF directive evidence to UNKNOWN for
# that plate. 5 s covers the observed slow completions; the other plate reads
# on this path allow 30 s, so this stays the tightest budget in selection.
LINKS_TIMEOUT = 5
QUECHUA = "https://w3id.org/intigraph/quechua/ns#"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


# Never sample a prefix of a large snapshot. That would favour whichever
# candidates the tracker happened to return first.
MAX_CANDIDATES = 512


def recruitment_links(tracker, ids, *, root=None):
    """Direct typed evidence only. A plate link can also mean label or ancestry."""
    from .operator_capture import SOURCE_KIND
    from .quipu import resolve_onto
    from .seeds_plate import _iri, root_context_query

    try:
        ids = sorted(set(ids))
        if not ids:
            return frozenset()
        if len(ids) > MAX_CANDIDATES or any(len(i) > 128 or not ID.fullmatch(i) for i in ids):
            return None
        onto = resolve_onto(root=root)
        namespaces = tuple(dict.fromkeys((QUECHUA, onto, *operator_policy.current(root).vocabulary_aliases)))
        targets = {prefix + ident: ident for ident in ids
                   for prefix in (onto, "https://seeds.local/item/")}
        types = " ".join(_iri(ns + "Directive") for ns in namespaces)
        edges = " ".join(_iri(ns + "trackedBy") for ns in namespaces)
        values = " ".join(map(_iri, targets))
        # Bind targets inside each branch so neither scans all directives.
        # The capture writer links only ontology item IRIs.
        captured = " ".join(_iri(onto + ident) for ident in ids)
        kind = _iri(onto + "sourceKind")
        query = f"""SELECT DISTINCT ?target WHERE {{
            {{
                VALUES ?target {{ {values} }} VALUES ?edge {{ {edges} }}
                VALUES ?type {{ {types} }}
                ?directive ?edge ?target ; a ?type .
            }} UNION {{
                VALUES ?target {{ {captured} }}
                ?directive <{QUECHUA}aboutWorkItem> ?target ;
                    a <{QUECHUA}Directive>, {_iri(onto + "OperatorMessage")} ;
                    {kind} "{SOURCE_KIND}" .
                FILTER NOT EXISTS {{ ?directive {kind} ?other . FILTER(?other != "{SOURCE_KIND}") }}
            }}
            FILTER(isIRI(?directive))
        }} LIMIT {len(targets) + 1}"""
        result = root_context_query(tracker.prove_store(), query, LINKS_TIMEOUT)
        rows = result["rows"]
        if (result.get("error") or result.get("stale") or result.get("partial") or result.get("has_more")
                or result.get("truncated") is not False or not isinstance(rows, list)
                or type(result.get("count")) is not int or result["count"] != len(rows)
                or len(rows) > len(targets)):
            return None
        return frozenset(targets[row["target"]] for row in rows)
    except Exception:
        # A failed optional read cannot turn a complete ready list into a hold.
        return None


class Links(dict):
    def __init__(self):
        super().__init__()
        self.parents = {}
        self.epics = set()


def link_query(onto, graph=None, *, policy):
    from .seeds_plate import _iri
    branches = []
    namespaces = (QUECHUA, *policy.vocabulary_aliases)
    relations = [onto + "trackedBy"]
    for ns in namespaces:
        relations.extend((ns + "trackedBy", ns + "aboutWorkItem"))
    for ns in (onto, *namespaces):
        for relation in relations:
            branches.append(f"{{ ?d a {_iri(ns + 'Directive')} ; {_iri(relation)} ?t . }}")
    labels = policy.directive_labels
    prefixes = "".join(f"STRSTARTS(STR(?d), {json.dumps(onto + label + '-')}) || " for label in labels)
    direct = ("{ { " + " UNION ".join(branches) + " } "
              + f"OPTIONAL {{ ?d {_iri(onto + 'directiveKind')} ?kind }} "
              + f"FILTER(BOUND(?kind) || {prefixes}"
              + f"STRSTARTS(STR(?d), {json.dumps(onto + 'om-')})) }}")
    branches = [direct]
    if graph is not None:
        ephemeral = graph + '#seeds-ephemeral'
        # Closed evidence leaves accumulate indefinitely. A closed intermediate
        # can still connect live work in either graph to a directive epic.
        has_children = " || ".join(
            f"EXISTS {{ GRAPH {_iri(source)} {{ ?descendant <https://schema.org/isPartOf> ?child }} }}"
            for source in (graph, ephemeral)
        )
        for current in (graph, ephemeral):
            shadow = (f"FILTER NOT EXISTS {{ GRAPH {_iri(ephemeral)} {{ ?t a <https://schema.org/Action> }} }} "
                      if current == graph else '')
            for label in labels:
                branches.append(f'{{ GRAPH {_iri(current)} {{ ?t <https://schema.org/keywords> {json.dumps(label)} }} '
                                + shadow + f'BIND({json.dumps("label:" + label)} AS ?d) }}')
            branches.append(f'{{ GRAPH {_iri(current)} {{ ?t <https://seeds.local/ontology/issueType> "epic" }} '
                            + shadow + 'BIND("epic" AS ?d) }')
            branches.append(f'{{ GRAPH {_iri(current)} {{ ?child <https://schema.org/isPartOf> ?t }} '
                            + f'FILTER(NOT EXISTS {{ GRAPH {_iri(current)} {{ ?child <https://seeds.local/ontology/status> "closed" }} }} '
                            + f'|| {has_children}) '
                            + shadow.replace('?t ', '?child ')
                            + 'BIND(CONCAT("parent:", STR(?child)) AS ?d) }')
    dataset = ""
    if seeds_reader.split():
        dataset = "FROM <urn:quipu:graph:root> "
        if graph is not None:
            dataset += f"FROM NAMED {_iri(graph)} FROM NAMED {_iri(ephemeral)} "
    return ("SELECT DISTINCT (STR(?d) AS ?directive) (STR(?t) AS ?target) ?kind " + dataset + "WHERE { "
            + " UNION ".join(branches) + f" }} LIMIT {MAX_LINKS + 1}")


def read_links(root, *, proof=None):
    from ._deadline_http import post
    from .quipu import resolve_onto, resolve_server
    from .query_identity import declared_query_identity, read_headers
    onto = resolve_onto(root=root)
    policy = operator_policy.current(root)
    query = link_query(onto, proof.graph if proof else None, policy=policy)
    with declared_query_identity("st-directive-links", operation="directive-links"):
        server = proof.quipu_url if proof else resolve_server(root=root)
        raw = post(server.rstrip("/") + "/query",
                   json.dumps({"query": query}),
                   {"Content-Type": "application/json", "X-Quipu-Client": "st", **read_headers(), **seeds_reader.headers(server)},
                   timeout=LINKS_TIMEOUT, max_bytes=MAX_BYTES,
                   strict=seeds_reader.split())
    result = json.loads(raw)
    if seeds_reader.split():
        seeds_reader.check(result)
    rows = result.get("rows") if isinstance(result, dict) else None
    if (not isinstance(result, dict) or result.get("error") or result.get("truncated") is not False
            or not isinstance(rows, list) or type(result.get("count")) is not int
            or result["count"] != len(rows) or len(rows) > MAX_LINKS):
        raise ValueError("directive links completeness UNKNOWN")
    links = Links()
    excluded = set()
    labels = policy.directive_labels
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
        elif (directive == 'epic' or directive in {'label:' + label for label in labels}) and proof is not None:
            key = directive
        elif directive.startswith(onto):
            key = directive[len(onto):]
            if 'kind' in row:
                if row['kind'] != 'operator':
                    excluded.add(key)
                    continue
            elif not key.startswith((*(label + '-' for label in labels), 'om-')):
                continue
        else:
            continue
        ident = None
        for prefix in (onto, "https://seeds.local/item/"):
            if target.startswith(prefix):
                ident = unquote(target[len(prefix):])
                break
        if ident and ID.fullmatch(ident):
            if directive == 'epic':
                links.epics.add(ident)
            elif parent is not None:
                links.parents.setdefault(child, set()).add(ident)
            else:
                links.setdefault(ident, set()).add(key)
    # Conflicting kinds must not depend on result order.
    for keys in links.values():
        keys.difference_update(excluded)
    return links


def annotate(rows, links, *, root=None):
    """Copy rows; never let persisted/stale derived flags supply evidence.

    links=None preserves UNKNOWN, while an empty complete index proves no RDF
    links. Labels remain independent positive evidence even during an outage.
    """
    by_id = {r['id']: r for r in rows}
    result = []
    directive_labels = operator_policy.current(root).directive_labels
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
            parent_row = by_id.get(current, {})
            eligible = (current == ident or parent_row.get('issue_type') == 'epic'
                        or current in getattr(links, 'epics', ()))
            if eligible and links is not None:
                found.update(f"{key}" + (f" via {current}" if current != ident else "")
                             for key in links.get(current, ()))
            if links is not None:
                pending.extend(getattr(links, 'parents', {}).get(current, ()))
            labels = parent_row.get('labels') or []
            if isinstance(labels, str):
                labels = labels.split(',')
            if eligible:
                found.update('label:' + label + (f' via {current}' if current != ident else '')
                             for label in directive_labels if label in labels)
            # A dotted identifier alone proves neither ancestry nor epic type.
            parent = parent_row.get('parent_id') or parent_row.get('parent')
            if isinstance(parent, str) and ID.fullmatch(parent):
                pending.append(parent)
            for dependency in parent_row.get('dependencies') or []:
                if isinstance(dependency, dict) and dependency.get('type') == 'parent-child':
                    parent = dependency.get('depends_on_id')
                    if isinstance(parent, str) and ID.fullmatch(parent):
                        pending.append(parent)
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
    marked = annotate(rows, links, root=root)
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
