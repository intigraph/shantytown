"""Exact native fields for work-item display and deferral observations.

The SDK show includes comments and reverse dependencies. WorkItem discards
those, so hydrating them amplifies every display and deferral read-back. Keep the fields
and outgoing dependency classification in one bounded observation instead.
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta
from urllib.parse import quote, unquote

from . import query_terms
from .beads import _is_placeholder_dep
from .protocols import WorkItem, blocker_kind, rank_order
from .seeds_plate import SCHEMA, SEEDS, BLOCKED_ON, blocked_on, _iri, typed_cells_query as _query

TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
BLOCKS = BLOCKED_ON[0]  # canonical internal read slot; configured legacy spellings fold onto it
EDGES = (BLOCKS, SCHEMA + "isPartOf", "http://purl.org/dc/terms/relation",
         "http://www.w3.org/ns/prov#wasDerivedFrom")
FIELDS = (TYPE, SCHEMA + "identifier", SCHEMA + "name", LABEL,
          SCHEMA + "agent", SCHEMA + "dateModified", SCHEMA + "keywords",
          SCHEMA + "version",
          SEEDS + "ontology/status", SEEDS + "ontology/priority",
          SCHEMA + "description", SEEDS + "ontology/notes", SEEDS + "ontology/agentContext",
          SCHEMA + "scheduledTime", SCHEMA + "result",
          SCHEMA + "dateCreated", "http://www.w3.org/2002/12/cal/ical#due",
          SEEDS + "ontology/issueType", SEEDS + "ontology/askDefault",
          SEEDS + "ontology/expiresAt", SEEDS + "ontology/unblocks",
          SEEDS + "ontology/rank", SEEDS + "ontology/lane", *EDGES)
TARGET_FIELDS = (TYPE, SCHEMA + "identifier", SCHEMA + "name", LABEL,
                 SEEDS + "ontology/status")
def wire_fields():
    return (*FIELDS, *blocked_on()[1:])


def wire_edges():
    return (*EDGES, *blocked_on()[1:])
CAP = 10000
XSD = "http://www.w3.org/2001/XMLSchema#"


def _time(value):
    # The SDK uses XSD spelling, not UTC conversion: preserve nonzero
    # offsets and trim fractional zeros without discarding nanoseconds.
    dated = re.fullmatch(r"(\d{4}-\d\d-\d\d)(Z|[+-]\d\d:\d\d)", value)
    if dated:
        try:
            datetime.fromisoformat(dated[1])
        except ValueError:
            return value
        return dated[1] + ("Z" if dated[2] in ("+00:00", "-00:00") else dated[2])
    matched = re.fullmatch(
        r"(\d{4}-\d\d-\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)?",
        value,
    )
    if not matched:
        return value
    date, hour, minute, second, fraction, zone = matched.groups()
    if date.startswith("0000"):
        raise ValueError("item time year unsupported")
    if zone and zone != "Z" and (zone[1:3] > "14" or (zone[1:3] == "14" and zone[4:] != "00")):
        return value
    if hour == "24" and minute == second == "00" and not (fraction or "").strip("0"):
        try:
            date = (datetime.fromisoformat(date) + timedelta(days=1)).date().isoformat()
            hour = "00"
        except ValueError:
            return value
    try:
        datetime.fromisoformat(f"{date}T{hour}:{minute}:{second}{zone or ''}")
    except ValueError:
        return value
    fraction = (fraction or "").rstrip("0")
    if zone in ("+00:00", "-00:00"):
        zone = "Z"
    return f"{date}T{hour}:{minute}:{second}" + ("." + fraction if fraction else "") + (zone or "")


#: The ?kind a row carries when the store could not report the literal's type.
UNREPORTED = "unreported"


def _value(row):
    predicate, value, kind = row["p"], row["o"], row["kind"]
    if predicate not in wire_fields():
        raise ValueError("unexpected item predicate")
    if predicate == SEEDS + "ontology/lane":
        return value if kind == XSD + "string" and value in (
            'now', 'next', 'later', 'triage', 'icebox') else None
    if kind == UNREPORTED:
        raise ValueError(f"item field {predicate} has a type the store did not report")
    if predicate == TYPE or predicate in wire_edges() or predicate == SEEDS + "ontology/unblocks":
        if kind != "iri":
            raise ValueError("item reference is not an IRI")
    elif predicate == SEEDS + "ontology/expiresAt":
        if kind != XSD + "dateTime":
            raise ValueError("Ask expiry type unsupported")
        value = _time(value)
    elif predicate == SCHEMA + "version":
        if kind != XSD + "integer" or not re.fullmatch(r"[+]?\d+", value):
            raise ValueError("item revision type unreadable")
        revision = int(value)
        if not 1 <= revision <= 18446744073709551615:
            raise ValueError("item revision outside supported range")
        value = str(revision)
    elif predicate == SEEDS + "ontology/priority":
        if kind != XSD + "integer" or not re.fullmatch(r"[+-]?\d+", value):
            raise ValueError("item priority type unreadable")
        value = str(int(value))
    elif predicate == SCHEMA + "agent" and kind == "iri":
        prefix = SEEDS + "principal/"
        if not value.startswith(prefix):
            raise ValueError("item principal unsupported")
        value = unquote(value[len(prefix):])
    elif predicate == SEEDS + "ontology/rank":
        if kind != XSD + "string":
            raise ValueError("item rank type unsupported")
        rank_order(value)
    elif predicate in (SCHEMA + "dateModified", SCHEMA + "scheduledTime",
                       SCHEMA + "dateCreated", "http://www.w3.org/2002/12/cal/ical#due"):
        if kind not in (XSD + "string", XSD + "dateTime", XSD + "date"):
            raise ValueError("item time type unsupported")
        value = _time(value)
    elif kind != XSD + "string":
        raise ValueError("item text type unsupported")
    return value


def _one(facts, predicate, default=None):
    values = facts.get(predicate, set())
    if len(values) > 1:
        raise ValueError("item field has contradictory values")
    return next(iter(values), default)


def _name(facts):
    return _one(facts, SCHEMA + "name", _one(facts, LABEL, ""))


ROW_KEYS = frozenset({"graph", "s", "p", "o", "kind"})


def _subject_facts(rows, graphs, subject):
    found = {}
    unreadable_lanes = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != ROW_KEYS:
            # Name the field: refusing a whole item anonymously sent the reader
            # hunting (aegis-bug), and the predicate is the one fact it needs.
            if not isinstance(row, dict):
                raise ValueError("item field row unreadable: not an object")
            problems = [f"lacks {k}" for k in sorted(ROW_KEYS - set(row))]
            problems += [f"extra {k}" for k in sorted(set(row) - ROW_KEYS)]
            raise ValueError(f"item field row unreadable: {row.get('p', '?')} "
                             + ", ".join(problems))
        if row["graph"] not in graphs or not all(isinstance(v, str) for v in row.values()):
            raise ValueError("item field scope unreadable")
        if row["s"] == subject:
            facts = found.setdefault(row["graph"], {})
            predicate = BLOCKS if row["p"] in blocked_on() else row["p"]
            value = _value(row)
            if predicate == SEEDS + "ontology/lane" and value is None:
                unreadable_lanes.add((row["o"], row["kind"]))
            facts.setdefault(predicate, set()).add(value)
    if len(found) > 1:
        raise ValueError("item appears in both project graphs")
    if unreadable_lanes:
        # A display-only lane must not hide the rest of an otherwise readable item.
        detail = ", ".join(f"{value!r} ({kind})" for value, kind in sorted(unreadable_lanes))
        print(f"st: item {_target_id(subject)} lane unreadable: {detail}; lane UNKNOWN",
              file=sys.stderr)
    return next(iter(found.values()), {})


def _target_id(subject):
    prefix = SEEDS + "item/"
    if not subject.startswith(prefix):
        raise ValueError("unsupported dependency subject")
    identifier = unquote(subject[len(prefix):])
    if not identifier or prefix + quote(identifier, safe="") != subject:
        raise ValueError("dependency identity unreadable")
    return identifier


LEGACY = SEEDS + "ontology/revision"


def _fields_query(graphs, subject, *, check_schema=False):
    source_fields = " || ".join(f"?p = {_iri(p)}" for p in wire_fields())
    target_fields = " || ".join(f"?p = {_iri(p)}" for p in TARGET_FIELDS)
    edges = " || ".join(f"?edge = {_iri(p)}" for p in wire_edges())
    branches = []
    for graph in graphs:
        if check_schema:
            # Match the board-wide legacy ASK even when this item is absent.
            # A single witness per graph keeps old ledgers within the row cap.
            branches.append(
                f"{{ SELECT ?graph ?s ?p ?value WHERE {{ "
                f"GRAPH {_iri(graph)} {{ ?legacy {_iri(LEGACY)} ?revision }} "
                f"BIND({_iri(graph)} AS ?graph) BIND({_iri(LEGACY)} AS ?s) "
                f"BIND({_iri(LEGACY)} AS ?p) BIND({_iri(LEGACY)} AS ?value) "
                f"}} LIMIT 1 }}")
        branches.append(
            f"{{ GRAPH {_iri(graph)} {{ {_iri(subject)} ?p ?value . "
            f"FILTER({source_fields}) }} BIND({_iri(subject)} AS ?s) "
            f"BIND({_iri(graph)} AS ?graph) }}"
        )
        for target_graph in graphs:
            branches.append(
                f"{{ GRAPH {_iri(graph)} {{ {_iri(subject)} ?edge ?s . FILTER({edges}) }} "
                # A FILTER inside the right GRAPH hides its bound-subject
                # lookup. Hoist this predicate-only filter: it references no
                # left-hand variable and preserves the graph and bag semantics.
                f"GRAPH {_iri(target_graph)} {{ ?s ?p ?value . }} FILTER({target_fields}) "
                f"BIND({_iri(target_graph)} AS ?graph) }}"
            )
    if query_terms.enabled():
        return ("SELECT ?graph ?s ?p ?value WHERE { "
                + " UNION ".join(branches) + f" }} LIMIT {CAP}")
    # Verbose JSON emits native integers and structured dates. Project lexical
    # strings and independent RDF kinds so a string
    # priority or literal dependency cannot impersonate an integer or IRI.
    # DATATYPE() is UNBOUND on the deployed Quipu for an xsd:date literal
    # (measured 2026-10-14 on aegis-l42's date-only scheduledTime, while
    # xsd:dateTime reports normally), and an unbound ?kind dropped the key from
    # the row. The date type is then PROVEN with sameTerm/STRDT, never guessed
    # from the lexical form, and anything still unreported says so explicitly.
    date = _iri(XSD + "date")
    kind = (f'IF(isIRI(?value), "iri", COALESCE(STR(DATATYPE(?value)), '
            f'IF(sameTerm(?value, STRDT(STR(?value), {date})), "{XSD}date", "{UNREPORTED}"), '
            f'"{UNREPORTED}"))')
    return ('SELECT ?graph ?s ?p (STR(?value) AS ?o) '
            f'({kind} AS ?kind) WHERE {{ '
            + " UNION ".join(branches) + f" }} LIMIT {CAP}")


PRESENCE_CHUNK = 64


def present_items(tracker, identifiers) -> set[str]:
    """The ids among `identifiers` with ANY fact on the board, in one query
    per PRESENCE_CHUNK ids.

    The publication guard read every four-character token of a public diff
    with its own exact item query: dozens of Seeds requests per job. This
    answer is a superset of read_item's: an id absent here is exactly its
    ItemNotFound, and a present id must still take read_item's identity checks.
    Each branch binds its subject, as read_item does; a VALUES-bound subject
    took 6.6 s of store time against 0.02 s for this shape, measured live.
    """
    identifiers = sorted(set(identifiers))
    for identifier in identifiers:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier):
            raise ValueError("item ID must be an opaque identifier, not a path")
    proof = tracker.prove_store()
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    present = set()
    for start in range(0, len(identifiers), PRESENCE_CHUNK):
        subjects = {SEEDS + "item/" + quote(identifier, safe=""): identifier
                    for identifier in identifiers[start:start + PRESENCE_CHUNK]}
        branches = " UNION ".join(
            f"{{ GRAPH {_iri(graph)} {{ {_iri(subject)} ?p ?value }} "
            f'BIND("{subject}" AS ?item) }}'
            for subject in subjects for graph in graphs)
        result = _query(proof, f"SELECT DISTINCT ?item WHERE {{ {branches} }}", tracker.timeout,
                        verbose=True)
        if query_terms.enabled() and result.get("columns") != ["item"]:
            raise ValueError("unexpected item presence columns")
        if result.get("truncated") or result.get("partial") or result.get("has_more"):
            raise ValueError("item presence read incomplete")
        for row in result["rows"]:
            cell = row.get("item") if isinstance(row, dict) else None
            cell = cell.get("value") if isinstance(cell, dict) else cell
            if cell not in subjects:
                raise ValueError("item presence row unreadable")
            present.add(subjects[cell])
    return present


def read_item(tracker, identifier, *, display=False):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier):
        raise ValueError("item ID must be an opaque identifier, not a path")
    # A positive old-format observation keeps its SDK adapter. An unreadable
    # native projection never authorizes hydration or an empty result.
    if not display and not tracker._use_remote_projection():
        return tracker.get(identifier)
    proof = tracker.prove_store()
    if not proof.graph:
        return tracker.get(identifier)
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    subject = SEEDS + "item/" + quote(identifier, safe="")
    # /query's default flat formatter compacts IRI values to CURIEs. Machine
    # identity/predicate readers require the expanded wire representation.
    query = _fields_query(graphs, subject, check_schema=display)
    result = _query(proof, query, tracker.timeout, verbose=True)
    if query_terms.enabled() and set(result["columns"]) != {"graph", "s", "p", "value"}:
        raise ValueError("unexpected item projection columns")
    rows = result["rows"]
    if len(rows) >= CAP:
        raise ValueError("item field row ceiling reached")
    if query_terms.enabled():
        rows = [query_terms.item_row(row) for row in rows]
    if display and any(
        {"graph": graph, "s": LEGACY, "p": LEGACY, "o": LEGACY, "kind": "iri"} in rows
        for graph in graphs
    ):
        return tracker.get(identifier)
    facts = _subject_facts(rows, graphs, subject)
    if not facts:
        from .tracker_result import ItemNotFound
        raise ItemNotFound("exact native item absent")
    if (facts.get(TYPE) != {SCHEMA + "Action"}
            or _one(facts, SCHEMA + "identifier") != identifier):
        raise LookupError("exact native item absent or identity unsupported")
    status = _one(facts, SEEDS + "ontology/status")
    if status not in ("open", "hooked", "in_progress", "blocked", "deferred", "closed", "tombstone"):
        raise ValueError("item status unreadable")
    priority = _one(facts, SEEDS + "ontology/priority")
    if priority not in ("0", "1", "2", "3", "4"):
        raise ValueError("item priority unreadable")
    dependencies = []
    for edge in EDGES:
        for target in sorted(facts.get(edge, set())):
            target_id = _target_id(target)
            other = _subject_facts(rows, graphs, target)
            if other and (other.get(TYPE) != {SCHEMA + "Action"}
                          or _one(other, SCHEMA + "identifier") != target_id):
                raise ValueError("dependency identity unsupported")
            dependencies.append({"id": target_id, "title": _name(other),
                                 "status": _one(other, SEEDS + "ontology/status"),
                                 "dependency_type": "blocks" if edge == BLOCKS else "context"})
    assignee = _one(facts, SCHEMA + "agent")
    revision = _one(facts, SCHEMA + "version")
    return WorkItem(
        id=identifier, title=_name(facts), status=status, assignee=assignee,
        revision=int(revision) if revision is not None else None,
        priority=int(priority), description=_one(facts, SCHEMA + "description", ""),
        notes=_one(facts, SEEDS + "ontology/notes") or None,
        defer_until=_one(facts, SCHEMA + "scheduledTime") or None,
        close_reason=_one(facts, SCHEMA + "result"),
        updated_at=_one(facts, SCHEMA + "dateModified", ""),
        blocker_kind=blocker_kind(sorted(facts.get(SCHEMA + "keywords", set()))),
        open_blockers=tuple(d["id"] for d in dependencies
                            if d["dependency_type"] == "blocks" and d["status"] != "closed"
                            and not _is_placeholder_dep(d)),
        unreadable_deps=sum(_is_placeholder_dep(d) for d in dependencies),
        rank=_one(facts, SEEDS + "ontology/rank"),
        lane=_one(facts, SEEDS + "ontology/lane"),
        issue_type=_one(facts, SEEDS + "ontology/issueType"),
        unblocks=(_one(facts, SEEDS + "ontology/unblocks") or "").removeprefix(SEEDS + "item/") or None,
        default=_one(facts, SEEDS + "ontology/askDefault"),
        expires_at=_one(facts, SEEDS + "ontology/expiresAt"),
        due_at=_one(facts, "http://www.w3.org/2002/12/cal/ical#due"),
        created_at=_one(facts, SCHEMA + "dateCreated"),
        labels=tuple(sorted(facts.get(SCHEMA + "keywords", set()))),
        agent_context=_one(facts, SEEDS + "ontology/agentContext"),
    )
