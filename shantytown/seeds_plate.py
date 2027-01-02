"""Read-only schema.org Seeds projections for plates and crew advice.

Never fetch retained import blobs or descriptions. Unsupported/malformed wire
shapes are UNKNOWN; a failed projection must not trigger full-board hydration.
"""

from __future__ import annotations

import json
from functools import wraps
from datetime import datetime, timezone
import re
import time
from urllib.parse import quote, unquote, urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .item_status import ITEM_STATUSES, KNOWN_STATUSES, NONTERMINAL, OWNER_STATUSES, PLATE_STATUSES, REVIEW_WAITS
from .answer import Answer
from . import operator_policy, owner_plate_metrics
from .owner_display_cache import shared_owner_display
from .query_identity import read_headers, declared_read_operation, declared_query_identity, seeds_read_client
from . import seeds_reader, seeds_read_cache, seeds_push_read, query_terms

SCHEMA = "https://schema.org/"
SEEDS = "https://seeds.local/"
QUECHUA = "https://w3id.org/intigraph/quechua/ns#"
BLOCKED_ON = (QUECHUA + "blockedOn",)


def blocked_on(root=None):
    """The canonical blockedOn edge plus the earlier namespace spellings this
    deployment's stored facts may still use ([operator] vocabulary_aliases).
    Read aliases only: nothing is written under them."""
    return BLOCKED_ON + tuple(ns + "blockedOn" for ns in operator_policy.current(root).vocabulary_aliases)


def blocked_on_pattern(subject, target):
    """Explicit read aliases for one published Quechua edge, no write fallback."""
    return "{ " + " UNION ".join("{ " + subject + " <" + iri + "> " + target + " }"
                                  for iri in blocked_on()) + " } "


MESSAGE_PATTERN = json.dumps(r"^\s*(inbox:|mail:)")


def message_record_filter(subject: str = "?s") -> str:
    from .inbox import legacy_inbox_enabled
    if not legacy_inbox_enabled():
        return ""
    return (f"FILTER NOT EXISTS {{ {subject} <{SCHEMA}name> ?message . "
            f"FILTER(REGEX(STR(?message), {MESSAGE_PATTERN})) }} ")


def ask_record_filter(subject: str = "?s") -> str:
    """Explicit Ask records belong to the overseer, never a crew count."""
    return (f'FILTER NOT EXISTS {{ {subject} <{SEEDS}ontology/issueType> "ask" }} ')


def ops_record_filter(subject: str = "?s") -> str:
    """SPARQL that drops operations records (aegis-8dda.1) from a count.

    The same markers as inbox.is_ops_record: seeds issue type "ops" or a
    producer label. Empty when ST_OPS_RECORD_EXCLUSION=0 (rollback).
    """
    from .inbox import OPS_RECORD_LABELS, OPS_RECORD_TYPES, _ops_exclusion_enabled
    if not _ops_exclusion_enabled():
        return ""
    labels = ", ".join(json.dumps(label) for label in sorted(OPS_RECORD_LABELS))
    kinds = ", ".join(json.dumps(kind) for kind in sorted(OPS_RECORD_TYPES))
    return (f"FILTER NOT EXISTS {{ {subject} <{SCHEMA}keywords> ?opsLabel . "
            f"FILTER(LCASE(STR(?opsLabel)) IN ({labels})) }} "
            f"FILTER NOT EXISTS {{ {subject} <{SEEDS}ontology/issueType> ?opsKind . "
            f"FILTER(LCASE(STR(?opsKind)) IN ({kinds})) }} ")
FIELDS = {
    **{SEEDS + "ontology/" + native: public for native, public in (
        ("specVersion", "spec_version"), ("specPreviousVersion", "spec_previous_version"),
        ("specChangedAt", "spec_changed_at"), ("specSummary", "spec_summary"),
        ("specAckVersion", "spec_ack_version"), ("specAckActor", "spec_ack_actor"))},
    SCHEMA + "identifier": "id",
    SCHEMA + "isPartOf": "parent",
    SCHEMA + "name": "title",
    SCHEMA + "agent": "assignee",
    SCHEMA + "dateModified": "updated_at",
    SCHEMA + "dateCreated": "created_at",
    SCHEMA + "keywords": "labels",
    SEEDS + "ontology/agentContext": "agent_context",
    SEEDS + "ontology/status": "status",
    SEEDS + "ontology/priority": "priority",
    SEEDS + "ontology/revision": "revision",
    SEEDS + "ontology/rank": "rank",
    SEEDS + "ontology/lane": "lane",
    SEEDS + "ontology/issueType": "issue_type",
    SEEDS + "ontology/externalBlockerState": "external_blocker_state",
    SCHEMA + "scheduledTime": "defer_until",
    SEEDS + "ontology/deferUntil": "defer_until",
    "http://www.w3.org/2002/12/cal/ical#due": "due_at",
}

# Only changes to the candidate/guard relation require full selection again.
# Priority, rank and defer fields do not select subjects here: changed selected
# subjects reload their fields, while unselected scheduling changes cannot add
# a candidate. Keep identity, status and guard dependencies global.
OWNER_MEMBERSHIP = frozenset({
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#type",
    SCHEMA + "agent", SCHEMA + "name",
    *(SEEDS + "ontology/" + name for name in (
        "status", "issueType", "specVersion", "blockedOn", "revision")),
    *BLOCKED_ON,
})


def owner_membership():
    return OWNER_MEMBERSHIP | frozenset(blocked_on())


def _iri(value: str) -> str:
    parsed = urlsplit(value)
    if not parsed.scheme or any(c in value for c in '<>"{}\\\r\n\t '):
        raise ValueError("invalid graph IRI")
    return "<" + value + ">"


def _query(proof, query: str, timeout: int, *, verbose: bool = False) -> dict:
    from .tend_read_reuse import query as reuse_query
    if verbose or seeds_reader.split():
        return _query_live(proof, query, timeout, verbose=verbose)
    return reuse_query(proof, query, timeout,
                       lambda: _query_live(proof, query, timeout))


def _query_live(proof, query: str, timeout: int, *, verbose: bool = False) -> dict:
    timeout = seeds_read_cache.projection_timeout(timeout)
    if seeds_reader.split():
        return seeds_read_cache.routed_read(
            proof.quipu_url, lambda: _query_wire(proof, query, seeds_read_cache.projection_timeout(timeout),
                                                 verbose=verbose))
    if not seeds_read_cache.primary_reads_required() and seeds_push_read.enabled():
        if verbose:
            raise ValueError("push read cannot provide primary profiling evidence")
        # aegis-fzu: the az3d re-enable was rolled back because one refusal left
        # the board UNKNOWN. A read the projection cannot serve now says so and
        # takes the direct read below; it never becomes an empty answer.
        if not seeds_push_read.refused(proof):
            try:
                return _validate_query(seeds_push_read.read(proof, query, timeout), query)
            except (ValueError, TypeError) as refusal:
                seeds_push_read.fall_back(proof, refusal)

    def fetch():
        return _query_wire(proof, query, timeout, verbose=verbose)

    # Explicit profiling must observe a real execution, not cached timing.
    if verbose:
        return fetch()
    return seeds_read_cache.read(
        proof.quipu_url, query, timeout, opener=urlopen, fetch=fetch,
        validate=lambda result: _validate_query(result, query),
    )


def typed_cells_query(proof, query: str, timeout: int, *, verbose: bool = True) -> dict:
    """Select one representation and transport before reading any rows."""
    if verbose is not True:
        raise ValueError("typed cells require the verbose wire representation")
    with declared_query_identity("st-typed-cells", operation="typed-cells"):
        timeout = seeds_read_cache.projection_timeout(timeout)
        if query_terms.enabled():
            if not seeds_reader.split() and seeds_push_read.enabled():
                if seeds_read_cache.primary_reads_required():
                    raise ValueError("primary profiling unavailable on the projection")
                result = seeds_push_read.read(proof, query, timeout, typed=True)
            else:
                result = _query_wire(proof, query, timeout, typed=True,
                                     declared_agent="st-typed-cells")
            return query_terms.validate(result)
        return _query_wire(proof, query, timeout, verbose=True, declared_agent="st-typed-cells")


def root_context_query(proof, query: str, timeout: int, *, verbose: bool = True) -> dict:
    """ROOT evidence is outside the board projection, regardless of its health."""
    if verbose is not True:
        raise ValueError("ROOT context requires the verbose wire representation")
    if seeds_reader.split():
        select, where, pattern = query.partition(" WHERE {")
        if not where:
            raise ValueError("ROOT context query lacks an explicit dataset boundary")
        query = select + " FROM <urn:quipu:graph:root>" + where + pattern
    with declared_query_identity("st-context-root", operation="root-context"):
        return _query_wire(proof, query, seeds_read_cache.projection_timeout(timeout),
                           verbose=True, declared_agent="st-context-root")


def _query_wire(proof, query: str, timeout: int, *, verbose: bool = False,
                declared_agent: str | None = None, typed=False) -> dict:
    headers = {"Content-Type": "application/json", "X-Quipu-Client": seeds_read_client()}
    headers.update(read_headers())
    headers.update(seeds_reader.headers(proof.quipu_url))
    if declared_agent is not None:
        if declared_agent not in ("st-typed-cells", "st-context-root"):
            raise ValueError("unsupported declared typed/ROOT reader")
        # An inherited QUIPU_AGENT normally wins caller attribution. These two
        # explicit read contracts must remain separately measurable even then.
        headers["X-Quipu-Agent"] = declared_agent
    if typed:
        headers["Accept"] = query_terms.MEDIA
    payload = {"query": query}
    if verbose:
        payload["verbose"] = True
    request = Request(
        proof.quipu_url.rstrip("/") + "/query",
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    from .quipu_read_budget import open_read
    opener = seeds_reader.open_query if seeds_reader.split() else urlopen
    with open_read(proof.quipu_url, request, timeout=timeout, opener=opener) as response:
        if response.status != 200:
            raise ValueError("plate query did not succeed")
        if typed and response.headers.get("Content-Type") != query_terms.MEDIA:
            raise ValueError("typed projection media type mismatch")
        limit = query_terms.LIMIT if typed else 8 * 1024 * 1024
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("plate response byte budget reached")
        result = json.loads(body)
    if seeds_reader.split():
        seeds_reader.check(result)
    return _validate_query(result, query)


def _validate_query(result, query: str) -> dict:
    if not isinstance(result, dict):
        raise TypeError("invalid plate response")
    if query.lstrip().startswith("ASK"):
        if type(result.get("result")) is not bool:
            raise ValueError("schema observation unreadable")
        return result
    rows = result.get("rows")
    if (
        result.get("truncated") is not False
        or not isinstance(rows, list)
        or type(result.get("count")) is not int
        or result["count"] != len(rows)
    ):
        raise ValueError("plate query did not prove completeness")
    return result


@declared_read_operation("uses-native-schema")
def uses_native_schema(proof, *, timeout: int = 30) -> bool:
    """A positive legacy revision marker retains the SDK adapter.

    Do not read an older assignedTo/label ledger as an empty schema.org board.
    Unreadable format checks raise; they never authorize a hydration fallback.
    """
    branches = [f"{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/revision> ?revision }} }}"
                for graph in (proof.graph, proof.graph + "#seeds-ephemeral")]
    return not _query(proof, "ASK { " + " UNION ".join(branches) + " }", timeout)["result"]


@declared_read_operation("closed-status")
def closed_status(proof, identifier: str, *, timeout: int = 30) -> Answer[bool]:
    """Fresh exact status for a closed: condition, without dependency hydration."""
    how = "Seeds exact condition status; shared and ephemeral graphs"
    try:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("empty condition identifier")
        subject = _iri(SEEDS + "item/" + quote(identifier, safe=""))
        graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
        branches = [
            f"{{ GRAPH {_iri(graph)} {{ {subject} a <{SCHEMA}Action> . "
            f"OPTIONAL {{ {subject} <{SCHEMA}identifier> ?id }} "
            f"OPTIONAL {{ {subject} <{SEEDS}ontology/status> ?status }} }} "
            f"BIND({json.dumps(graph)} AS ?graph) }}"
            for graph in graphs
        ]
        rows = _query(proof, "SELECT ?graph ?id ?status WHERE { "
                      + " UNION ".join(branches) + " } LIMIT 10", timeout)["rows"]
        # No match, a shadow, or contradictory values are UNKNOWN, not unmet.
        if len(rows) != 1 or rows[0].get("graph") not in graphs:
            raise ValueError("condition status absent or ambiguous")
        row = rows[0]
        if row.get("id") != identifier or row.get("status") not in ITEM_STATUSES:
            raise ValueError("condition identity or status unsupported")
        return Answer.complete_read(row["status"] == "closed", how=how)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return Answer.capped(False, how=how, caveat=f"condition status unreadable: {error}")


@declared_read_operation("comment-landed")
def comment_landed(proof, identifier: str, index: int, body: str, *,
                   timeout: int = 30) -> Answer[bool]:
    """Exact read of ONE comment: does <item>/comment/<index> hold this body?

    A comment write's readback (aegis-n0wc). Listing the item's comments reads
    its whole comment family, 3-4 s of quipu store time on a long-running item;
    this reads one subject. True only for exactly one row that is a
    schema:Comment on this item at this position with this exact text. Absent,
    ambiguous or different is False (complete) or capped (unreadable), never
    a guess.
    """
    how = "Seeds exact comment subject; shared and ephemeral graphs"
    try:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("empty item identifier")
        if type(index) is not int or index < 1:
            raise ValueError("comment position must be a positive integer")
        item = SEEDS + "item/" + quote(identifier, safe="")
        subject = _iri(item + "/comment/" + str(index))
        graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
        branches = [
            f"{{ GRAPH {_iri(graph)} {{ {subject} a <{SCHEMA}Comment> ; "
            f"<{SCHEMA}parentItem> ?parent ; <{SCHEMA}position> ?position ; "
            f"<{SCHEMA}text> ?text }} BIND({json.dumps(graph)} AS ?graph) }}"
            for graph in graphs
        ]
        rows = _query(proof, "SELECT ?graph ?parent ?position ?text WHERE { "
                      + " UNION ".join(branches) + " } LIMIT 10", timeout)["rows"]
        if not rows:
            return Answer.complete_read(False, how=how)
        if len(rows) != 1:
            raise ValueError("comment subject ambiguous")
        row = rows[0]
        same = (row.get("graph") in graphs and row.get("parent") == item
                and str(row.get("position")) == str(index) and row.get("text") == body)
        return Answer.complete_read(same, how=how)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return Answer.capped(False, how=how, caveat=f"comment unreadable: {error}")


@declared_read_operation("pull-request-records")
def pull_request_records(proof, address: str, job: str | None = None, *,
                         timeout: int = 30) -> Answer[list[dict]]:
    """What st wrote on items about one pull request; raises when unreadable.

    `waiting`: the "Waiting for merge" comments on the items whose external
    reference is exactly `address`. `run`: the result record of `job`, the job
    whose branch the pull request is from, with `at`, when st wrote it (None when
    the board does not say). The caller decides which of them
    prove anything. Both are exact lookups, never a text search of the board.
    """
    branches = []
    for graph in (proof.graph, proof.graph + "#seeds-ephemeral"):
        first = json.dumps(f"Waiting for merge: {address}\n")
        branches.append(
            f"{{ GRAPH {_iri(graph)} {{ ?i <{SEEDS}ontology/externalRef> {json.dumps(address)} . "
            f"?c <{SCHEMA}parentItem> ?i ; <{SCHEMA}author> ?a ; <{SCHEMA}text> ?text . "
            f'FILTER(STRSTARTS(STR(?text), {first})) }} BIND("waiting" AS ?kind) }}')
        if job:
            branches.append(
                f"{{ GRAPH {_iri(graph)} {{ ?r <{SCHEMA}name> {json.dumps('Ephemeral run result: ' + job)} ; "
                f"<{SCHEMA}creator> ?a ; <{SCHEMA}isPartOf> ?i ; <{SCHEMA}description> ?text . "
                f'OPTIONAL {{ ?r <{SCHEMA}dateCreated> ?at }} }} BIND("run" AS ?kind) }}')
    rows = _query(proof, "SELECT ?kind (STR(?i) AS ?item) (STR(?a) AS ?author) (STR(?at) AS ?created) ?text WHERE { "
                  + " UNION ".join(branches) + " } LIMIT 200", timeout)["rows"]
    if len(rows) >= 200:
        raise ValueError("pull request record row budget reached")
    records = []
    for row in rows:
        if (row.get("kind") not in ("waiting", "run")
                or not all(isinstance(row.get(key), str) for key in ("item", "author", "text"))
                or not row["item"].startswith(SEEDS + "item/")):
            raise ValueError("unexpected pull request record")
        records.append(dict(kind=row["kind"], text=row["text"], at=_written(row.get("created")),
                            item=unquote(row["item"].removeprefix(SEEDS + "item/")),
                            author=unquote(row["author"].removeprefix(SEEDS + "principal/"))))
    return Answer.complete_read(records, how="Seeds records of one exact pull request address")


def _written(value) -> float | None:
    """A creation time as a Unix time; None when the record has no usable one."""
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return at.timestamp() if at.tzinfo else None


@declared_read_operation("review-results")
def review_results(proof, repo: str, pr: int, *, timeout: int = 30) -> Answer[list[dict]]:
    """Every recorded review result of one pull request, oldest first; raises
    when unreadable. See review_gate.result for the row.

    Two reads. The exact close reason of run evidence keeps the first one off a
    text scan of the whole board (1.4 to 3 s measured). The second reads the
    comments of exactly those parents: the receipt there names the head. Both
    go to the primary, since a merge follows from what they do not show.
    """
    from . import review_gate
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or type(pr) is not int:
        raise ValueError("invalid pull request")
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    prefix = json.dumps(review_gate.result_prefix(repo, pr))

    def read(branches, columns, limit):
        rows = _query(proof, f"SELECT {columns} WHERE {{ " + " UNION ".join(branches)
                      + f" }} LIMIT {limit}", timeout)["rows"]
        if len(rows) >= limit:
            raise ValueError("review result row budget reached")
        return rows

    with seeds_read_cache.exact_reads(), seeds_read_cache.direct_reads():
        found = read([
            f"{{ GRAPH {_iri(graph)} {{ ?i <{SCHEMA}result> \"Completed run evidence\" ; "
            f"<{SCHEMA}isPartOf> ?parent ; <{SCHEMA}creator> ?a ; <{SCHEMA}dateCreated> ?at ; "
            f"<{SCHEMA}description> ?text . FILTER(STRSTARTS(STR(?text), {prefix})) }} }}"
            for graph in graphs],
            "(STR(?i) AS ?item) (STR(?parent) AS ?of) (STR(?a) AS ?author) (STR(?at) AS ?created) ?text", 200)
        for row in found:
            if (not all(isinstance(row.get(key), str) for key in ("item", "of", "author", "created", "text"))
                    or not row["item"].startswith(SEEDS + "item/")):
                raise ValueError("unexpected review result")
        comments = {}
        parents = sorted({row["of"] for row in found})
        for row in read([
                f"{{ GRAPH {_iri(graph)} {{ ?c <{SCHEMA}parentItem> {_iri(parent)} ; <{SCHEMA}text> ?text . "
                f'FILTER(STRSTARTS(STR(?text), "Ephemeral review: ")) }} BIND({json.dumps(parent)} AS ?of) }}'
                for graph in graphs for parent in parents], "?of ?text", 1000) if parents else ():
            if row.get("of") not in parents or not isinstance(row.get("text"), str):
                raise ValueError("unexpected review receipt")
            comments.setdefault(row["of"], []).append(row["text"])
    timed = []
    for row in found:
        at = datetime.fromisoformat(row["created"].replace("Z", "+00:00"))
        if at.tzinfo is None:
            raise ValueError("review result without a time zone")
        timed.append((at, review_gate.result(
            repo, pr, unquote(row["item"].removeprefix(SEEDS + "item/")),
            unquote(row["author"].removeprefix(SEEDS + "principal/")), row["text"],
            comments.get(row["of"], ()), at.timestamp())))
    # Times are whole seconds: in a tie the rejection counts as the newer one.
    timed.sort(key=lambda pair: (pair[0], pair[1]["verdict"] in review_gate.BLOCKING))
    return Answer.complete_read([row for _, row in timed],
                                how="Seeds review evidence of one exact pull request")


@declared_read_operation("run-results")
def run_results(proof, identifier: str, title: str, *, timeout: int = 30) -> Answer[list[dict]]:
    """Every item whose title is exactly `title`, under any parent; raises when unread.

    A caller creates an item when this finds none, so an empty answer must be
    proof. It is read from the primary, and the same answer must show the parent
    `identifier`: a graph of another board or an older format has no such title
    either."""
    parent = SEEDS + "item/" + quote(identifier, safe="")
    branches = []
    for graph in (proof.graph, proof.graph + "#seeds-ephemeral"):
        branches.append(f"{{ GRAPH {_iri(graph)} {{ {_iri(parent)} a <{SCHEMA}Action> }} "
                        f'BIND("parent" AS ?kind) }}')
        branches.append(f"{{ GRAPH {_iri(graph)} {{ ?r <{SCHEMA}name> {json.dumps(title)} . "
                        f"OPTIONAL {{ ?r <{SCHEMA}isPartOf> ?of }} "
                        f"OPTIONAL {{ ?r <{SEEDS}ontology/status> ?status }} "
                        f"OPTIONAL {{ ?r <{SCHEMA}description> ?text }} }} "
                        f'BIND("result" AS ?kind) }}')
    with seeds_read_cache.exact_reads(), seeds_read_cache.direct_reads():
        rows = _query(proof, "SELECT ?kind (STR(?r) AS ?item) (STR(?of) AS ?parent) ?status ?text WHERE { "
                      + " UNION ".join(branches) + " } LIMIT 100", timeout)["rows"]
    if len(rows) >= 100:
        raise ValueError("run result row budget reached")
    if sum(row.get("kind") == "parent" for row in rows) != 1:
        raise ValueError("run result parent absent or ambiguous")

    def name(value):
        if not isinstance(value, str) or not value.startswith(SEEDS + "item/"):
            raise ValueError("unexpected run result")
        return unquote(value.removeprefix(SEEDS + "item/"))

    found = []
    for row in rows:
        if row.get("kind") == "result":
            found.append(dict(id=name(row.get("item")), status=row.get("status"), text=row.get("text"),
                              parent=None if row.get("parent") is None else name(row["parent"])))
        elif row.get("kind") != "parent":
            raise ValueError("unexpected run result")
    return Answer.complete_read(found, how="Seeds items of one exact title")


@declared_read_operation("closed-statuses")
def closed_statuses(proof, identifiers, *, timeout: int = 30, batch_size=25) -> dict[str, bool | None]:
    """Bounded candidate-only conditions; never a pre-mutation freshness check.

    Each target retains the single-reader's exact identity, shadow and status
    rules. A failed batch remains UNKNOWN without serial hydration retries.
    """
    targets = list(dict.fromkeys(identifiers))
    verdicts = dict.fromkeys(targets)
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    for offset in range(0, len(targets), batch_size):
        batch = targets[offset:offset + batch_size]
        try:
            branches = []
            for identifier in batch:
                if not isinstance(identifier, str) or not identifier.strip():
                    raise ValueError("empty condition identifier")
                subject = _iri(SEEDS + "item/" + quote(identifier, safe=""))
                for graph in graphs:
                    branches.append(
                        f"{{ GRAPH {_iri(graph)} {{ {subject} a <{SCHEMA}Action> . "
                        f"OPTIONAL {{ {subject} <{SCHEMA}identifier> ?id }} "
                        f"OPTIONAL {{ {subject} <{SEEDS}ontology/status> ?status }} }} "
                        f"BIND({json.dumps(identifier)} AS ?requested) "
                        f"BIND({json.dumps(graph)} AS ?graph) }}")
            rows = _query(proof, "SELECT ?requested ?graph ?id ?status WHERE { "
                          + " UNION ".join(branches) + " } LIMIT 1000", timeout)["rows"]
            if len(rows) >= 1000:
                raise ValueError("condition batch row budget reached")
            grouped = {identifier: [] for identifier in batch}
            for row in rows:
                if row.get("requested") not in grouped or row.get("graph") not in graphs:
                    raise ValueError("unexpected condition batch identity")
                grouped[row["requested"]].append(row)
            for identifier, found in grouped.items():
                if len(found) != 1:
                    continue
                row = found[0]
                if row.get("id") == identifier and row.get("status") in ITEM_STATUSES:
                    verdicts[identifier] = row["status"] == "closed"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass  # This batch stays UNKNOWN; the other batches remain independent.
    return verdicts


@declared_read_operation("item-revisions")
def item_revisions(proof, identifiers, *, timeout: int = 30) -> dict[str, int]:
    """Native revisions of exact items, one query per 50. Raises when unreadable.

    An item that is absent, ambiguous or without an integer revision is left
    out: the caller then has no proof it is unchanged and must read it exactly.
    """
    targets = list(dict.fromkeys(identifiers))
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    revisions = {}
    for offset in range(0, len(targets), 50):
        batch = targets[offset:offset + 50]
        # Bind each subject in its own branch, as present_items does: a
        # VALUES-bound subject was measured hundreds of times slower.
        branches = [
            f"{{ GRAPH {_iri(graph)} {{ {_iri(SEEDS + 'item/' + quote(identifier, safe=''))} "
            f"<{SCHEMA}version> ?revision }} BIND({json.dumps(identifier)} AS ?requested) }}"
            for identifier in batch for graph in graphs]
        rows = _query(proof, "SELECT ?requested ?revision WHERE { "
                      + " UNION ".join(branches) + " } LIMIT 1000", timeout)["rows"]
        if len(rows) >= 1000:
            raise ValueError("revision batch row budget reached")
        found = {}
        for row in rows:
            if row.get("requested") not in batch:
                raise ValueError("unexpected revision batch identity")
            found.setdefault(row["requested"], []).append(row.get("revision"))
        revisions.update({identifier: values[0] for identifier, values in found.items()
                          if len(values) == 1 and type(values[0]) is int})
    return revisions


#: Rows one open-children batch may return. A batch that reaches it may have
#: been cut short, so every parent in it is UNKNOWN rather than undercounted.
CHILD_ROW_LIMIT = 500
CHILD_BATCH = 25


@declared_read_operation("velocity-open-children")
def open_children(proof, parents, *, limit: int = CHILD_ROW_LIMIT,
                  timeout: int = 30) -> dict[str, int | None]:
    """Open-child counts for exact parent ids; None is UNKNOWN, never zero.

    The stale-ready checker skips a parent with open children, so a zero read
    from a failed or cut-short query would let it close an epic whose work is
    still running. Each parent is addressed by its exact item IRI in the
    store's explicit shared and ephemeral graphs, under a declared row limit.
    A parent is UNKNOWN when: the batch failed, timed out or did not prove
    completeness; the batch reached `limit`; the parent is absent or shadowed;
    or any child has no status, several statuses or one outside the vocabulary.
    """
    targets = list(dict.fromkeys(parents))
    verdicts: dict[str, int | None] = dict.fromkeys(targets)
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    for offset in range(0, len(targets), CHILD_BATCH):
        batch = targets[offset:offset + CHILD_BATCH]
        try:
            iris = {}
            for identifier in batch:
                if not isinstance(identifier, str) or not identifier.strip():
                    raise ValueError("empty parent identifier")
                iris[SEEDS + "item/" + quote(identifier, safe="")] = identifier
            # Each parent is named in its own branches. The same query with the
            # parents in VALUES took seconds and often timed out on a busy
            # server, which made every candidate of the pass UNKNOWN.
            branches = []
            for iri in iris:
                for graph in graphs:
                    bind = f"BIND({_iri(iri)} AS ?parent) BIND({json.dumps(graph)} AS ?graph) "
                    branches.append(f"{{ GRAPH {_iri(graph)} {{ {_iri(iri)} a <{SCHEMA}Action> }} "
                                    f'{bind}BIND("parent" AS ?kind) }}')
                    branches.append(f"{{ GRAPH {_iri(graph)} {{ ?child <{SCHEMA}isPartOf> {_iri(iri)} . "
                                    f"OPTIONAL {{ ?child <{SEEDS}ontology/status> ?status }} }} "
                                    f'{bind}BIND("child" AS ?kind) }}')
            result = _query(proof, "SELECT ?kind ?parent ?graph ?child ?status WHERE { "
                          + " UNION ".join(branches) + f" }} LIMIT {int(limit)}", timeout)
            if (result.get("partial", False) is not False
                    or result.get("complete", True) is not True
                    or result.get("has_more", False) is not False):
                raise ValueError("partial child inventory")
            rows = result["rows"]
            if len(rows) >= limit:
                raise ValueError("open-children row limit reached")
            present = {identifier: 0 for identifier in batch}
            statuses: dict[str, dict[str, set]] = {identifier: {} for identifier in batch}
            for row in rows:
                identifier = iris.get(row.get("parent"))
                if identifier is None or row.get("graph") not in graphs:
                    raise ValueError("unexpected open-children identity")
                if row.get("kind") == "parent":
                    present[identifier] += 1
                elif row.get("kind") == "child" and isinstance(row.get("child"), str):
                    statuses[identifier].setdefault(row["child"], set()).add(row.get("status"))
                else:
                    raise ValueError("unexpected open-children row")
            for identifier in batch:
                children = statuses[identifier].values()
                if present[identifier] != 1 or any(
                        len(found) != 1 or next(iter(found)) not in ITEM_STATUSES
                        for found in children):
                    continue
                verdicts[identifier] = sum(1 for found in children if found != {"closed"})
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass  # This batch stays UNKNOWN; other batches remain independent.
    return verdicts


def _feed_owner_clause(owners: tuple[str, ...]) -> str:
    # queue_state/hauls accepts any crew-path spelling ending in this worker.
    # Principal IRIs encode path slashes, so match both wire representations.
    names = tuple(dict.fromkeys(a.split("/")[-1] for a in owners))
    alternatives = "|".join(re.escape(n) for name in names
                            for n in dict.fromkeys((name, quote(name, safe=""))))
    if not alternatives:
        return "FILTER(false) "
    pattern = json.dumps(r"(^|/|%2F)(" + alternatives + r")$")
    return f"?s <{SCHEMA}agent> ?owner . FILTER(REGEX(STR(?owner), {pattern})) "


@declared_read_operation("owner-shape-supported")
def owner_shape_supported(proof, agent: str | tuple[str, ...], *, timeout: int = 30) -> bool:
    branches = _unsupported_owner_branches(proof, agent)
    return not branches or not _query(
        proof, "ASK { " + " UNION ".join(branches) + " }", timeout)["result"]


def _candidate_tail(only_specs: bool, messages_only: bool, include_messages: bool) -> str:
    """Spec and message restrictions shared by every candidate arm."""
    return ((f"?s <{SEEDS}ontology/specVersion> ?specGeneration . " if only_specs else "")
            + (f"?s <{SCHEMA}name> ?title . "
               f"FILTER(REGEX(STR(?title), {MESSAGE_PATTERN})) "
               if messages_only else "" if include_messages else
               message_record_filter()))


def _owner_terms(agent: str) -> list[str]:
    """Wire spellings of one owner: full and short name, literal and principal IRI."""
    return [term for owner in dict.fromkeys((agent, agent.split("/")[-1]))
            for term in (json.dumps(owner),
                         _iri(SEEDS + "principal/" + quote(owner, safe="")))]


def _unsupported_owner_branches(proof, agent):
    """The same counterexample relation for standalone and inbox admission."""
    if isinstance(agent, tuple):
        clauses = [_feed_owner_clause(agent)] if agent else []
    else:
        clauses = [f"?s <{SCHEMA}agent> {term} . "
                   for term in _owner_terms(agent)]
    if not clauses:
        return []
    known = "(" + ", ".join(map(json.dumps, KNOWN_STATUSES)) + ")"
    if not isinstance(agent, tuple):
        # aegis-ygz F1: one arm per graph. The owner spellings bind through
        # VALUES, and the two refusal conditions (an unknown status with no
        # known one, or no plain status at all) are one condition: no plain
        # known status. Both consumers are existential (ASK, any problem row),
        # so the set is what matters; the old per-spelling, per-condition UNION
        # arms cost the reader one scan of every owner item per arm.
        owners = " ".join(_owner_terms(agent))
        return [f"{{ GRAPH {_iri(graph)} {{ VALUES ?o {{ {owners} }} "
                f"?s <{SCHEMA}agent> ?o . "
                f"FILTER EXISTS {{ ?s a <{SCHEMA}Action> }} "
                f"FILTER NOT EXISTS {{ ?s <{SEEDS}ontology/status> ?good . "
                f"FILTER(isLiteral(?good) && sameTerm(?good, STR(?good)) && ?good IN {known}) }} }} }}"
                for graph in (proof.graph, proof.graph + "#seeds-ephemeral")]
    branches = []
    for graph in (proof.graph, proof.graph + "#seeds-ephemeral"):
        for clause in clauses:
            # Restrict the candidate relation before joining owners and types.
            # Missing status and unknown-only status retain the original refusal.
            for candidate, missing_plain in (
                (f"?s <{SEEDS}ontology/status> ?bad . FILTER(?bad NOT IN {known}) "
                 f"FILTER NOT EXISTS {{ ?s <{SEEDS}ontology/status> ?good . FILTER(?good IN {known}) }} ",
                 False),
                # A plain-value guard admits the server's indexed anti-join.
                # Non-plain-only statuses are already refused by the other
                # branch; a known plain status still permits mixed values.
                (f"?s a <{SCHEMA}Action> . "
                 f"FILTER NOT EXISTS {{ ?s <{SEEDS}ontology/status> ?any . "
                 f"FILTER(isLiteral(?any) && sameTerm(?any, STR(?any))) }} ",
                 True),
            ):
                # Roster owners only (exact owners returned above). Admit bad
                # states before joining variable roster owners. The typed
                # absence arm can use Quipu's indexed anti-join; the other arm
                # need not check types for every known state. Only the typed
                # arm is DISTINCT (FILTER EXISTS semantics).
                projection = "DISTINCT ?s" if missing_plain else "?s ?bad"
                type_check = "" if missing_plain else f"FILTER EXISTS {{ ?s a <{SCHEMA}Action> }} "
                branches.append(
                    f"{{ GRAPH {_iri(graph)} {{ "
                    f"{{ SELECT {projection} WHERE {{ {candidate} }} }} "
                    f"{clause}{type_check} }} }}")
    return branches


class RenderShapeReads:
    """Positive shape observations scoped to one render and one proven store."""

    def __init__(self, *, inline_roster=False):
        self.supported = []
        # Crew keeps the render marker for frozen capacity reuse, while its
        # candidate query can prove the same shape without a separate ASK.
        self.inline_roster = inline_roster

    def check(self, proof, scope, *, timeout):
        names = frozenset(a.split("/")[-1] for a in scope) if isinstance(scope, tuple) else None
        if seeds_reader.split():
            return owner_shape_supported(proof, scope, timeout=timeout)
        for seen_proof, seen_names in self.supported:
            requested = names if names is not None else frozenset((scope.split("/")[-1],))
            if seen_proof == proof and requested <= seen_names:
                return True
        result = owner_shape_supported(proof, scope, timeout=timeout)
        # Only the suffix-matching roster scope can prove later narrower reads.
        # A refusal or exception must never become a cached positive result.
        if result and names is not None:
            self.supported.append((proof, names))
        return result


class FieldReadTimeout(seeds_read_cache.WatermarkMoved):
    """Restart the entire fenced read with a smaller subject batch."""
    def __init__(self, batch_size):
        super().__init__('HTTP 408 field projection; narrowing subject batch')
        self.batch_size = batch_size


class CandidateReadTimeout(seeds_read_cache.WatermarkMoved):
    """Restart with smaller constant-status candidate branch groups."""
    def __init__(self, batch_size):
        super().__init__('HTTP 408 candidate projection; narrowing branch group')
        self.batch_size = batch_size


def _retry_owner_projection(function):
    @wraps(function)
    def read(*args, **kwargs):
        tokens = kwargs.get("recovery_tokens", 3)
        if type(tokens) is not int or not 3 <= tokens <= 8:
            raise ValueError("owner projection recovery allowance must be 3..8")
        budget = {"remaining": tokens,
                  "deadline": time.monotonic() + 3 * kwargs.get("timeout", 30)}
        from .owner_display_cache import single_attempt
        if single_attempt():
            # n0wc: a Stop hook does not loop. It may restart ONCE after a
            # moved watermark or store change (routine under fleet writes);
            # an HTTP 408 narrowing restart is not retried, because restarting
            # a read the store already timed out is what saturates Quipu.
            # aegis-a5pr: the one-restart cap is its own counter. Setting the
            # shared recovery tokens to 2 also left a Stop read exactly ONE
            # entity repair, so a second concurrent write to any owner's item
            # during a lead's roster read marked every plate UNKNOWN. Repairs
            # keep the ordinary token allowance (and the time deadline).
            budget["restarts"] = 1
            budget["hook"] = True
        error = "projection changed"
        moved = False
        while budget["remaining"]:
            budget["remaining"] -= 1
            try:
                with seeds_read_cache.projection_reads(budget):
                    return function(*args, **kwargs)
            except seeds_read_cache.WatermarkMoved as changed:
                error = str(changed)
                timed_out = isinstance(changed, (CandidateReadTimeout, FieldReadTimeout))
                moved = not timed_out
                if moved:
                    owner_plate_metrics.movement()
                if budget.get("hook"):
                    if (timed_out or budget["restarts"] <= 0 or isinstance(
                            changed, seeds_read_cache.RepairBudgetExhausted)):
                        # No restart after a store timeout, after the one
                        # allowed restart, or when repairs used every token.
                        budget["remaining"] = 0
                    else:
                        budget["restarts"] -= 1
                if isinstance(changed, CandidateReadTimeout):
                    kwargs = {**kwargs, "candidate_batch_size": changed.batch_size}
                if isinstance(changed, FieldReadTimeout):
                    kwargs = {**kwargs, "field_batch_size": changed.batch_size}
                if "missing_sibling" in budget and isinstance(kwargs.get("shape_reads"), RenderShapeReads):
                    # Repeat render admission inside the fresh global fence.
                    kwargs["shape_reads"].supported.clear()
                if isinstance(changed, seeds_read_cache.StoreChanged):
                    budget["store_changed"] = True
                    admission = kwargs.get("shape_reads")
                    if isinstance(admission, RenderShapeReads):
                        admission.supported.clear()
                    # Explicit/render-scoped admission belongs to the old
                    # store. The restarted candidate pass must prove shape
                    # on the replacement, and later owners cannot reuse it.
                    kwargs = {**kwargs, "shape_reads": None}
                if budget["remaining"] and not seeds_read_cache.projection_pause(budget):
                    budget["remaining"] = 0
                    error = "owner projection total time budget reached"
                    moved = False
        if not timed_out:
            owner_plate_metrics.movement(terminal=True)
        if moved:
            from .owner_display_cache import CONSISTENCY_MOVED
            error = f"{CONSISTENCY_MOVED}: {error}"
        return Answer.capped(
            [], how="Seeds owner projection; shared and ephemeral graphs",
            caveat=f"owner plate unreadable within shared retry/time budget: {error}")
    return read


@declared_read_operation("owner-rows")
@owner_plate_metrics.observe
@shared_owner_display(RenderShapeReads)
@_retry_owner_projection
def owner_rows(proof, agent: str | None, *, timeout: int = 30,
               feed_owners: tuple[str, ...] | None = None,
               active_only: bool = False, capacity: bool = False,
               include_waits: bool = False,
               include_deferred: bool = False,
               plate_owners: tuple[str, ...] | None = None,
               include_messages: bool = False, shape_reads=None,
               decision: bool = False, messages_only: bool = False,
               include_closed: bool = False, only_specs: bool = False,
               readiness: bool = False,
               recovery_tokens: int = 3, field_batch_size: int = 250,
               candidate_batch_size: int | None = None) -> Answer[list[dict]]:
    how = (
        "Seeds owner-scoped plate fields"
        if agent is not None
        else "Seeds ready/active priority fields"
    ) + "; shared and ephemeral graphs"
    if feed_owners is not None:
        how = "Seeds Rule Zero idle-owner/unassigned fields; shared and ephemeral graphs"
    if include_deferred:
        how = "Seeds owner-scoped waiting-work metadata; shared and ephemeral graphs"
    try:
        if seeds_read_cache.store_admission_required():
            if not uses_native_schema(proof, timeout=timeout):
                raise ValueError("seeds store changed to unsupported schema")
        if (include_closed and not messages_only) or (messages_only and (
                agent is None or feed_owners is not None or plate_owners is not None
                or active_only or capacity or decision)):
            raise ValueError("ambiguous inbox projection scope")
        if active_only and feed_owners is None:
            raise ValueError("active projection requires an owner scope")
        if plate_owners is not None:
            if feed_owners is not None or agent is not None or active_only:
                raise ValueError("ambiguous roster scope")
            feed_owners = plate_owners
        scope = feed_owners if feed_owners is not None else agent
        if include_deferred and scope is None:
            raise ValueError("waiting-work metadata requires an owner scope")
        shape_check = shape_reads.check if shape_reads is not None else owner_shape_supported
        # Default owner/roster guards share the candidate observation. Keep
        # explicitly shared render-scoped observations intact.
        # No cross-read cache or failed-read fallback: every invocation checks
        # the same counterexample relation before hydrating any fields.
        inline_owner_guard = messages_only or (
            (isinstance(scope, str) or isinstance(scope, tuple) and bool(scope))
            and (shape_reads is None or (plate_owners is not None
                 and isinstance(shape_reads, RenderShapeReads)
                 and shape_reads.inline_roster))
        )
        if scope is not None and not inline_owner_guard and not shape_check(proof, scope, timeout=timeout):
            raise ValueError("owner has an unsupported or absent status")
        graph = proof.graph
        graphs = (graph, graph + "#seeds-ephemeral")
        owners = (
            tuple(dict.fromkeys((agent, agent.split("/")[-1])))
            if agent is not None
            else ()
        )
        if feed_owners is not None:
            owners = tuple(dict.fromkeys(owner for a in feed_owners
                                         for owner in (a, a.split("/")[-1])))
        branches = []
        for g in graphs:
            statuses = (
                (ITEM_STATUSES if include_closed else NONTERMINAL) if messages_only else
                OWNER_STATUSES
                if decision or (plate_owners is not None and capacity) else
                PLATE_STATUSES if plate_owners is not None else
                ("in_progress",) if active_only else
                ("open", "in_progress")
                if agent is None
                else OWNER_STATUSES if capacity
                else PLATE_STATUSES
            )
            if include_deferred and not active_only:
                statuses = tuple(dict.fromkeys((*statuses, *REVIEW_WAITS, "deferred")))
            terms = (
                [None]
                if agent is None and feed_owners is None
                else [
                    term
                    for owner in owners
                    for term in (
                        json.dumps(owner),
                        _iri(SEEDS + "principal/" + quote(owner, safe="")),
                    )
                ]
            )
            if feed_owners is not None and not active_only and plate_owners is None:
                # Only unassigned open candidates and the candidate workers'
                # own ready/active hauls can affect Rule Zero.
                branches.append(
                    f'{{ GRAPH {_iri(g)} {{ ?s a <{SCHEMA}Action> ; '
                    f'<{SEEDS}ontology/status> "open" . '
                    f'FILTER NOT EXISTS {{ ?s <{SCHEMA}agent> ?owner . '
                    'FILTER(STR(?owner) != "") } '
                    + message_record_filter() + '} '
                    + f'BIND({json.dumps(g)} AS ?graph) }}'
                )
            if feed_owners is not None:
                terms = [None] if feed_owners else []
            if terms and None not in terms:
                # aegis-ygz F1: exact owners bind every spelling and status
                # through VALUES in one arm per graph. The solution bag is the
                # same as one arm per (spelling, status); the reader paid one
                # pass per arm, which put the plate past its 999ms deadline.
                owner_clause = (f"VALUES ?o {{ {' '.join(terms)} }} ?s <{SCHEMA}agent> ?o . "
                                f"VALUES ?st {{ {' '.join(json.dumps(s) for s in statuses)} }} "
                                f"?s <{SEEDS}ontology/status> ?st . ")
                terms = []
                branches.append(
                    f"{{ GRAPH {_iri(g)} {{ {owner_clause}FILTER EXISTS {{ ?s a <{SCHEMA}Action> }} "
                    + _candidate_tail(only_specs, messages_only, include_messages)
                    + f"}} BIND({json.dumps(g)} AS ?graph) }}"
                )
            for term in terms:
                owner_clause = (_feed_owner_clause(feed_owners)
                                if feed_owners is not None
                                else (f"?s <{SCHEMA}agent> {term} . " if term else ""))
                # Fixed status leaves and an owner-driven type EXISTS keep
                # the broad Action class out of the candidate join.
                status_terms = tuple(json.dumps(status) for status in statuses)
                for status_term in status_terms:
                    branches.append(
                        f"{{ GRAPH {_iri(g)} {{ ?s <{SEEDS}ontology/status> {status_term} . "
                        f"{owner_clause}FILTER EXISTS {{ ?s a <{SCHEMA}Action> }} "
                        + _candidate_tail(only_specs, messages_only, include_messages) + "} "
                        f"BIND({json.dumps(g)} AS ?graph) }}"
                    )
        if inline_owner_guard:
            branches.append(
                "{ { " + " UNION ".join(_unsupported_owner_branches(proof, scope))
                + ' } BIND("unsupported-owner-status" AS ?problem) }'
            )
        query = (
            "SELECT (STR(?s) AS ?subject) ?graph "
            + ("?problem " if inline_owner_guard else "") + "WHERE { "
            + " UNION ".join(branches)
            + f" }} LIMIT {501 if only_specs else 10000}"
        )
        with seeds_read_cache.candidate_reads():
            candidates = []
            width = candidate_batch_size or len(branches)
            for offset in range(0, len(branches), width):
                group = branches[offset:offset + width]
                scoped_query = ("SELECT (STR(?s) AS ?subject) ?graph "
                    + ("?problem " if inline_owner_guard else "") + "WHERE { "
                    + " UNION ".join(group) + f" }} LIMIT {501 if only_specs else 10000}")
                try:
                    candidates.extend(_query(proof, scoped_query, timeout)["rows"])
                except HTTPError as error:
                    if recovery_tokens > 3 and error.code == 408 and len(group) > 1:
                        raise CandidateReadTimeout(max(1, len(group) // 2)) from error
                    raise
                if len(candidates) >= (501 if only_specs else 10000):
                    raise ValueError("plate candidate budget reached")
        if len(candidates) >= (501 if only_specs else 10000):
            raise ValueError("plate candidate budget reached")
        if inline_owner_guard and any("problem" in row for row in candidates):
            raise ValueError("owner has an unsupported or absent status")
        selected = {}
        for candidate in candidates:
            subject, graph = candidate.get("subject"), candidate.get("graph")
            if (
                not isinstance(subject, str)
                or not subject.startswith(SEEDS + "item/")
                or graph not in graphs
            ):
                raise ValueError("invalid plate candidate")
            if subject in selected and selected[subject] != graph:
                raise ValueError("seed appears in shared and ephemeral graphs")
            selected[subject] = graph
        # A valid ready cohort can exceed 10k scalar fields while remaining
        # well below the candidate cap. Budget the aggregate by its admitted
        # subjects, as ranking_rows does; each reply still has the same 10k
        # refusal boundary. Smaller batches leave room for optional fields
        # and labels instead of truncating the first 1,000-subject request.
        field_options = dict(budget=max(10000, len(selected) * (len(FIELDS) + 8)),
                             batch_size=field_batch_size, recover_timeouts=recovery_tokens > 3)
        if include_waits:
            field_options["fields"] = {**FIELDS, SEEDS + "ontology/notes": "notes"}
        if active_only or plate_owners is not None or decision:
            # Haul and crew plates need the native revision in the existing
            # field read. Do not hydrate individual items to recover it.
            field_options["fields"] = {**field_options.get("fields", FIELDS),
                                       SCHEMA + "version": "revision"}
        if readiness:
            field_options["evidence"] = readiness_evidence()
        grouped = _project_fields(proof, selected, graphs, timeout, **field_options)
        while True:
            try:
                seeds_read_cache.certify_projection(
                    proof.quipu_url, graphs, set(selected), owner_membership(), timeout, urlopen)
                break
            except seeds_read_cache.UnselectedMembershipChanges as change:
                # Only the fused candidate/guard relation can prove that a
                # foreign subject is still irrelevant. Custom admission keeps
                # the original complete restart, as do selected membership
                # changes and oversized affected sets.
                if not inline_owner_guard:
                    raise seeds_read_cache.WatermarkMoved("owner membership needs full admission")
                owner_plate_metrics.movement()
                seeds_read_cache.repair_entities(change)
                values = "VALUES ?s { " + " ".join(_iri(s) for s in sorted(change.membership)) + " } "
                scoped = query
                for graph in graphs:
                    # This is our fixed query compiler output, not arbitrary
                    # SPARQL. Bind within every candidate AND guard branch;
                    # factoring the UNION changes the refusal relation.
                    anchor = f"GRAPH {_iri(graph)} {{ "
                    if anchor not in scoped:
                        raise ValueError("owner membership query cannot be scoped")
                    scoped = scoped.replace(anchor, anchor + values)
                if _query(proof, scoped, timeout)["rows"]:
                    raise seeds_read_cache.WatermarkMoved("owner candidate or guard relation changed")
                subset = {subject: selected[subject] for subject in change.entities}
                if subset:
                    grouped.update(_project_fields(proof, subset, graphs, timeout, **field_options))
            except seeds_read_cache.EntityChanges as change:
                owner_plate_metrics.movement()
                seeds_read_cache.repair_entities(change)
                subset = {subject: selected[subject] for subject in change.entities}
                grouped.update(_project_fields(proof, subset, graphs, timeout, **field_options))
        rows = []
        for subject, row in grouped.items():
            from .protocols import rank_order
            rank_order(row.get("rank"), row.get("due_at"), row.get("created_at"))
            if row.get("status") in ("closed", "tombstone") and not include_closed:
                continue
            if (
                not all(isinstance(row.get(k), str) for k in ("id", "title", "status"))
                or not row["id"].strip()
                or (agent is not None and row.get("assignee") not in owners)
                or (plate_owners is not None and not include_deferred
                    and row.get("assignee") not in owners)
                or (include_deferred and not row.get("assignee"))
                or (feed_owners is not None and row.get("assignee")
                    and row["assignee"].split("/")[-1]
                    not in {a.split("/")[-1] for a in feed_owners})
                or ("assignee" in row and not isinstance(row["assignee"], str))
                or type(row.get("priority")) is not int
                or not 0 <= row["priority"] <= 4
                or (feed_owners is not None and plate_owners is None and not active_only
                    and (not isinstance(row.get("issue_type"), str)
                         or not row["issue_type"]))
                or row["status"] not in KNOWN_STATUSES
                or subject != SEEDS + "item/" + quote(row["id"], safe="")
            ):
                raise ValueError("incomplete or unsupported plate candidate")
            if readiness:
                row["ready"] = _evidence_ready(row)
            if messages_only:
                from .inbox import is_message
                if not is_message(row["title"]) or row["status"] == "tombstone":
                    raise ValueError("unexpected inbox candidate")
            if include_closed or row["status"] not in ("closed", "tombstone"):
                rows.append(row)
        return Answer.complete_read(rows, how=how)
    except seeds_read_cache.WatermarkMoved:
        raise  # The outer owner projection must restart, not just this query.
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return Answer.capped([], how=how, caveat=f"owner plate unreadable: {error}")


RANKING_ACTIVE = ("open", "hooked", "in_progress")
RANKING_WAITING = ("blocked", "deferred")
RANKING_MAX_ROWS = 5000


@declared_read_operation("ranking-rows")
def ranking_rows(proof, *, timeout: int = 30,
                 max_rows: int = RANKING_MAX_ROWS) -> Answer[list[dict]]:
    """Every cohort the administrator ranking digest reads, and nothing else.

    aegis-bzc: the digest used to ask owner_rows(None, include_deferred=True),
    which owner_rows refuses before any query (waiting-work metadata needs an
    owner scope), so every scheduled ranking reported PartialAnswer. That
    refusal stays; this is the dedicated, bounded board-wide reader.

    Cohorts, shared and ephemeral graphs, message titles excluded:
      - open, hooked and in_progress, any owner or none (plates and READY);
      - blocked and deferred unowned P0 (the digest's unowned-P0 line);
      - closed, blocked and deferred children (epic progress).

    Indexed shape (aegis-efa): every branch writes its selective constants
    (priority, status) BEFORE the type triple, because Quipu evaluates a
    pattern holding a type triple in written order. LIMIT is max_rows + 1, and
    reaching it is a PartialAnswer, never a silent cap. Any unreadable, changed
    or ambiguous candidate is UNKNOWN too.
    """
    how = "Seeds administrator ranking cohorts; shared and ephemeral graphs"
    try:
        if type(max_rows) is not int or max_rows < 1:
            raise ValueError("invalid ranking row budget")
        graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
        no_message = message_record_filter()
        unowned = (f"FILTER NOT EXISTS {{ ?s <{SCHEMA}agent> ?owner . "
                   'FILTER(STR(?owner) != "") } ')
        branches = []
        for g in graphs:
            for status in RANKING_ACTIVE:
                branches.append(
                    f"{{ GRAPH {_iri(g)} {{ ?s <{SEEDS}ontology/status> {json.dumps(status)} . "
                    f"?s a <{SCHEMA}Action> . {no_message}}} "
                    f"BIND({json.dumps(g)} AS ?graph) }}")
            for status in ("closed", "blocked", "deferred"):
                branches.append(
                    f"{{ GRAPH {_iri(g)} {{ ?s <{SEEDS}ontology/status> {json.dumps(status)} . "
                    f"?s <{SCHEMA}isPartOf> ?parent . "
                    f"?s a <{SCHEMA}Action> . {no_message}}} "
                    f"BIND({json.dumps(g)} AS ?graph) }}")
            for status in RANKING_WAITING:
                branches.append(
                    f"{{ GRAPH {_iri(g)} {{ ?s <{SEEDS}ontology/priority> 0 . "
                    f"?s <{SEEDS}ontology/status> {json.dumps(status)} . "
                    f"?s a <{SCHEMA}Action> . {unowned}{no_message}}} "
                    f"BIND({json.dumps(g)} AS ?graph) }}")
        query = ("SELECT DISTINCT (STR(?s) AS ?subject) ?graph WHERE { "
                 + " UNION ".join(branches) + f" }} LIMIT {max_rows + 1}")
        candidates = _query(proof, query, timeout)["rows"]
        if len(candidates) > max_rows:
            raise ValueError(f"ranking candidate budget reached ({max_rows})")
        selected = {}
        for candidate in candidates:
            subject, graph = candidate.get("subject"), candidate.get("graph")
            if (not isinstance(subject, str) or not subject.startswith(SEEDS + "item/")
                    or graph not in graphs):
                raise ValueError("invalid ranking candidate")
            if subject in selected and selected[subject] != graph:
                raise ValueError("seed appears in shared and ephemeral graphs")
            selected[subject] = graph
        grouped = _project_fields(proof, selected, graphs, timeout,
                                  budget=max(10000, max_rows * (len(FIELDS) + 8)))
        rows = []
        for subject, row in grouped.items():
            from .protocols import rank_order
            rank_order(row.get("rank"), row.get("due_at"), row.get("created_at"))
            status, owner = row.get("status"), row.get("assignee")
            if (
                not all(isinstance(row.get(k), str) for k in ("id", "title", "status"))
                or not row["id"].strip()
                or subject != SEEDS + "item/" + quote(row["id"], safe="")
                or (owner is not None and not isinstance(owner, str))
                or type(row.get("priority")) is not int
                or not 0 <= row["priority"] <= 4
                # A candidate whose fields now disagree with the cohort that
                # selected it changed during the read: UNKNOWN, not dropped.
                or not (status in RANKING_ACTIVE or (row.get("parent") and status in ("closed", "blocked", "deferred")) or (
                    status in RANKING_WAITING and not owner and row["priority"] == 0))
            ):
                raise ValueError("incomplete or changed ranking candidate")
            rows.append(row)
        return Answer.complete_read(rows, how=how)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return Answer.capped([], how=how, caveat=f"ranking cohorts unreadable: {error}")


@declared_read_operation("queue-rows")
def queue_rows(proof, *, timeout=30, lanes=('now', 'next')):
    """Only the capped live lanes asked for (both: at most 45 subjects); never a
    board scan. A reorder within Now reads Now alone: Next's occupancy cannot
    change Now's order, and an over-cap Next must not freeze it."""
    from .queue_policy import LANE_CAPS
    lanes = tuple(lanes)
    if not lanes or any(lane not in LANE_CAPS for lane in lanes) or len(set(lanes)) != len(lanes):
        raise ValueError(f'unknown queue lanes {lanes!r}')
    budget = sum(LANE_CAPS[lane] for lane in lanes)
    how = 'Seeds capped ' + '/'.join(lane.capitalize() for lane in lanes) + ' queue; shared and ephemeral graphs'
    try:
        graphs = (proof.graph, proof.graph + '#seeds-ephemeral')
        branches = []
        for graph in graphs:
            for lane in lanes:
                branches.append(
                    f'{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/lane> {json.dumps(lane)} . '
                    f'?s <{SEEDS}ontology/status> ?status . FILTER(?status != "closed") '
                    f'?s a <{SCHEMA}Action> ' + ask_record_filter() +
                    f'}} BIND({json.dumps(graph)} AS ?graph) }}')
        query = ('SELECT DISTINCT (STR(?s) AS ?subject) ?graph WHERE { '
                 + ' UNION '.join(branches) + f' }} LIMIT {budget + 1}')
        candidates = _query(proof, query, timeout)['rows']
        if len(candidates) > budget:
            raise ValueError('live lane cap or candidate budget exceeded')
        selected = {}
        for candidate in candidates:
            subject, graph = candidate.get('subject'), candidate.get('graph')
            if (not isinstance(subject, str) or not subject.startswith(SEEDS + 'item/')
                    or graph not in graphs or subject in selected):
                raise ValueError('queue identity or graph coverage UNKNOWN')
            selected[subject] = graph
        grouped = _project_fields(proof, selected, graphs, timeout)
        if set(grouped) != set(selected):
            raise ValueError('queue fields incomplete')
        from .queue_policy import validate
        rows = validate(list(grouped.values()))
        if any(row['lane'] not in lanes for row in rows):
            raise ValueError('queue row outside the requested lanes')
        for subject, row in grouped.items():
            if subject != SEEDS + 'item/' + quote(row['id'], safe=''):
                raise ValueError('queue subject changed')
        return Answer.complete_read(rows, how=how)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        return Answer.capped([], how=how, caveat=f'queue unreadable: {error}')


@declared_read_operation("blocked-alerts")
def blocked_alert_rows(proof, *, timeout=30):
    """Only the fields used by the stale and misstatus sweeps."""
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    branches = [
        f'{{ GRAPH {_iri(g)} {{ ?s <{SEEDS}ontology/status> "blocked" . '
        f'?s a <{SCHEMA}Action> }} BIND({json.dumps(g)} AS ?graph) }}'
        for g in graphs
    ]
    query = ("SELECT (STR(?s) AS ?subject) ?graph WHERE { "
             + " UNION ".join(branches) + " } LIMIT 1001")
    candidates = _query(proof, query, timeout)["rows"]
    if len(candidates) >= 1001:
        raise ValueError("blocked candidate budget reached")
    selected = {}
    for candidate in candidates:
        subject, graph = candidate["subject"], candidate["graph"]
        if (not subject.startswith(SEEDS + "item/") or graph not in graphs
                or subject in selected):
            raise ValueError("invalid or shadowed blocked candidate")
        selected[subject] = graph
    fields = {p: key for p, key in FIELDS.items() if key in {
        "id", "status", "title", "assignee", "labels", "priority", "created_at", "updated_at"}}
    grouped = _project_fields(proof, selected, graphs, timeout, fields=fields, batch_size=125)
    for subject, row in grouped.items():
        if (not isinstance(row.get("id"), str) or not row["id"].strip()
                or subject != SEEDS + "item/" + quote(row["id"], safe="")
                or row.get("status") != "blocked" or not isinstance(row.get("title"), str)
                or type(row.get("priority")) is not int
                or not isinstance(row.get("assignee", ""), str)):
            raise ValueError("incomplete or changed blocked candidate")
    return list(grouped.values())


def _project_fields(proof, selected, graphs, timeout, *, budget=10000, batch_size=500,
                    recover_timeouts=False, fields=None, evidence=None):
    """Bind every selected subject to the lean FIELDS; never hydrate bodies.

    `evidence` maps an extra predicate IRI -> (row key, pattern binding ?value).
    Those arms may repeat, so each is collected as a set.

    `selected` maps subject IRI -> the one graph that holds it. Raises on any
    budget, identity or ambiguity problem; callers turn that into UNKNOWN.
    """
    fields = FIELDS if fields is None else fields
    evidence = evidence or {}
    wire = []
    pairs = list(selected.items())
    # Discover scoped IDs first, then bind every subject and predicate.
    # Owner cohorts use smaller batches for dense scheduling metadata.
    # Ranking retains 500. Aggregate budgets never waive the per-response
    # row/byte caps, identity checks or ambiguous-field refusal.
    for offset in range(0, len(pairs), batch_size):
        chunk = pairs[offset : offset + batch_size]
        # Keep graph and predicate constant in each indexed branch.
        # A variable GRAPH/predicate pattern can scan the whole store
        # before joining VALUES on deployed engines.
        branches = []
        for g in graphs:
            bindings = " ".join(_iri(subject) for subject, graph in chunk if graph == g)
            if not bindings:
                continue
            # Repeating the entire subject list in every predicate arm
            # made the request grow by dozens of IRIs per plate entry.
            predicates = " UNION ".join(
                f"{{ ?s {_iri(predicate)} ?value . "
                f"BIND({json.dumps(predicate)} AS ?predicate) }}"
                for predicate in fields
            )
            branches.append(
                f"{{ GRAPH {_iri(g)} {{ VALUES ?s {{ {bindings} }} {predicates} }} "
                f"BIND({json.dumps(g)} AS ?graph) }}"
            )
            # A join inside the shared arm list is evaluated before the outer
            # VALUES binds ?s: it read every edge on the board, 2s against 20ms.
            branches.extend(
                f"{{ GRAPH {_iri(g)} {{ VALUES ?s {{ {bindings} }} {pattern} }} "
                f"BIND({json.dumps(predicate)} AS ?predicate) BIND({json.dumps(g)} AS ?graph) }}"
                for predicate, (_, pattern) in evidence.items()
            )
        query = (
            "SELECT (STR(?s) AS ?subject) ?graph ?predicate ?value WHERE { "
            + " UNION ".join(branches) + " } LIMIT 10000"
        )
        try:
            part = _query(proof, query, timeout)["rows"]
        except HTTPError as error:
            if recover_timeouts and error.code == 408 and len(chunk) > 1:
                raise FieldReadTimeout(max(1, len(chunk) // 2)) from error
            raise
        if len(part) >= 10000 or len(wire) + len(part) >= budget:
            raise ValueError("plate field budget reached")
        # The old UNION emitted graph then predicate then subject. Sharing
        # VALUES can interleave predicates by subject, changing which item
        # appears first when only some carry optional spec metadata.
        buckets = {(g, p): [] for g in graphs for p in (*fields, *evidence)}
        for field in part:
            key = (field.get("graph"), field.get("predicate"))
            if key not in buckets:
                raise ValueError("invalid plate field")
            buckets[key].append(field)
        for bucket in buckets.values():
            wire.extend(bucket)
    grouped = {}
    subjects = {}
    for field in wire:
        subject, g, p, value = (
            field.get(k) for k in ("subject", "graph", "predicate", "value")
        )
        if (
            not isinstance(subject, str)
            or not subject.startswith(SEEDS + "item/")
            or g not in graphs
            or selected.get(subject) != g
            or p not in fields and p not in evidence
        ):
            raise ValueError("invalid plate field")
        if subject in subjects and subjects[subject] != g:
            raise ValueError("seed appears in shared and ephemeral graphs")
        subjects[subject] = g
        row = grouped.setdefault(subject, {"labels": []})
        if p in evidence:
            row.setdefault(evidence[p][0], set()).add(value)
            continue
        key = fields[p]
        if key == "revision":
            # Revision is advisory for prompt backoff, never admission. Missing,
            # malformed or ambiguous versions must allow a prompt, not hide work.
            revision = value if type(value) is int and 1 <= value <= 2**64 - 1 else None
            row[key] = revision if key not in row or row[key] == revision else None
            continue
        if isinstance(value, dict):
            if set(value) != {"datatype", "value"} or key not in (
                "updated_at",
                "created_at",
                "defer_until",
                "due_at",
            ):
                raise ValueError("unsupported typed plate value")
            value = value["value"]
        if (
            key in ("assignee", "spec_ack_actor")
            and isinstance(value, str)
            and value.startswith(SEEDS + "principal/")
        ):
            from urllib.parse import unquote

            value = unquote(value[len(SEEDS + "principal/") :])
        if key == "parent":
            from urllib.parse import unquote
            if not isinstance(value, str) or not value.startswith(SEEDS + "item/"):
                raise ValueError("invalid parent item")
            value = unquote(value[len(SEEDS + "item/"):])
        if key == "notes" and (not isinstance(value, str) or len(value) > 65536):
            raise ValueError("quiet-wait notes exceed bounded text shape")
        if key == "external_blocker_state" and (not isinstance(value, str) or len(value) > 65536):
            raise ValueError("native gate ledger exceeds bounded text shape")
        if key == "labels":
            if not isinstance(value, str):
                raise ValueError("invalid label")
            if value not in row[key]:
                row[key].append(value)
        else:
            if key in row and row[key] != value:
                raise ValueError("ambiguous plate field")
            row[key] = value
    if set(grouped) != set(selected):
        raise ValueError("plate candidate disappeared during projection")
    return grouped


# Subjects per deferral field read (aegis-6c4). Each subject costs one branch
# per graph per field: measured on Quipu 0.16.x, 25 subjects cost 6004 against
# the server's structural limit of 4096 (~240 each), so EVERY first attempt at
# 25 was refused and halved: 25 wasted ~300KB requests per read, each a 400 in
# the server log. The halving below stays as the fallback if the limit drops.
# Derived, not hand-set: cost = subjects x 2 graphs x (FIELDS + notes) x 6 + 4,
# so adding a field (seeds:lane, aegis-6vto.4) cannot silently push the first
# attempt over the limit again.
_STRUCTURAL_LIMIT = 4096
DEFERRED_FIELD_BATCH = (_STRUCTURAL_LIMIT - 4) // (2 * (len(FIELDS) + 1) * 6)


def _deferred_field_rows(proof, pairs, graphs, fields, timeout):
    """Split only the server's explicit structural-cost request refusal.

    Keep one wall budget per original batch. No candidate is discarded: a
    singleton refusal makes the whole observation incomplete, naming the item.
    Other HTTP failures retain their original refusal without a retry.
    """
    deadline = time.monotonic() + timeout

    def read(chunk):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("deferral field time budget reached")
        branches = []
        for subject, _ in chunk:
            for graph in graphs:
                for predicate in fields:
                    branches.append(
                        f'{{ GRAPH {_iri(graph)} {{ {_iri(subject)} {_iri(predicate)} ?value }} '
                        f'BIND({_iri(subject)} AS ?s) BIND({_iri(predicate)} AS ?p) '
                        f'BIND({json.dumps(graph)} AS ?graph) }}'
                    )
        query = ("SELECT (STR(?s) AS ?subject) ?graph "
                 "(STR(?p) AS ?predicate) ?value WHERE { "
                 + " UNION ".join(branches) + " } LIMIT 10000")
        try:
            rows = _query(proof, query, remaining)["rows"]
            if time.monotonic() >= deadline:
                raise ValueError("deferral field time budget reached")
            return rows
        except HTTPError as error:
            if error.code != 400:
                raise
            try:
                message = json.loads(error.read(4096)).get("error")
            except (ValueError, AttributeError, OSError):
                message = None
            if not isinstance(message, str) or not re.fullmatch(
                r"SPARQL request is too deeply nested or too long a chain: "
                r"structural cost \d+ exceeds the limit of \d+\. "
                r"Split it into smaller requests\.", message
            ):
                raise
            if len(chunk) == 1:
                raise ValueError(f"deferral candidate {chunk[0][0]} UNKNOWN: "
                                 "structural request limit at batch size 1") from error
            middle = len(chunk) // 2
            return read(chunk[:middle]) + read(chunk[middle:])

    return read(pairs)


# Candidate membership depends on both date spellings and the two note markers.
# A type/status/date/note change anywhere can add a waiter; selected fields are
# separately fenced by certify_projection. Unrelated graph commits need no retry.
DEFERRED_MEMBERSHIP = frozenset({
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#type",
    SEEDS + "ontology/status", SCHEMA + "scheduledTime",
    SEEDS + "ontology/deferUntil", SEEDS + "ontology/notes",
})


def _retry_deferred_projection(function):
    @wraps(function)
    def read(*args, **kwargs):
        # ebu: never combine independently retried branches/fields from moving
        # snapshots. Recovery shares ONE caller deadline, not three new budgets.
        timeout = kwargs.get("timeout", 30)
        budget = {"remaining": 3, "deadline": time.monotonic() + timeout}
        error = "projection changed"
        while budget["remaining"]:
            budget["remaining"] -= 1
            remaining = budget["deadline"] - time.monotonic()
            if remaining <= 0:
                break
            try:
                with seeds_read_cache.projection_reads(budget):
                    return function(*args, **{**kwargs, "timeout": remaining})
            except seeds_read_cache.WatermarkMoved as changed:
                error = str(changed)
                if budget["remaining"] and not seeds_read_cache.projection_pause(budget):
                    break
        return Answer.capped([], how="Seeds deferred projection; shared and ephemeral graphs",
                             caveat="deferral snapshot retry/time budget reached: " + error)
    return read


@declared_read_operation("deferred-rows")
@_retry_deferred_projection
def deferred_rows(proof, *, timeout: int = 30, include_asks=False, target_ids=None) -> Answer[list[dict]]:
    """Project evaluation fields; fresh full detail still gates every release."""
    how = "Seeds deferred and dated-open candidate fields; shared and ephemeral graphs"
    fields = {**FIELDS, SEEDS + "ontology/notes": "notes"}
    # Selection, projection and certification share ONE caller deadline. Each
    # used to start its own allowance, so a 30 s read ran 34.7 s
    # and a blind sweep could not say which phase spent it. The trace is fixed
    # shape: phase names, seconds and counts, never query text or bodies.
    started = time.monotonic()
    deadline = started + timeout
    trace = {"phase": "select", "select": None, "queries": 0,
             "project": None, "batches": 0, "certify": None}
    mark = [started]

    def finish(phase, following):
        now = time.monotonic()
        trace[phase] = now - mark[0]
        trace["phase"] = following
        mark[0] = now

    def timings():
        def seconds(key):
            return "-" if trace[key] is None else f"{trace[key]:.2f}s"
        return (f"select={seconds('select')}/{trace['queries']}q "
                f"project={seconds('project')}/{trace['batches']}b "
                f"certify={seconds('certify')} budget={timeout:.0f}s")

    def left(phase):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"deferral {phase} time budget reached")
        return remaining
    # The operator's ask provenance field, from [operator]; the
    # config validates it as a lowercase identifier, so it is safe in SPARQL.
    ask_markers = [f"{prefix}_quote:" for prefix in operator_policy.current().notes_prefixes]
    try:
        graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
        branches = []
        # Status and the selective predicate come BEFORE the type triple:
        # Quipu joins in written order, and a leading `?s a Action` walked
        # every item on the board before the status narrowed it. The notes
        # scans below were the slowest reads of a tend pass (1.5-1.9 s each,
        # 7 s for six) and the pass's /query client cancels; status-first
        # selects the same subjects in about a sixteenth of the time.
        for graph in graphs:
            branches.append(
                f'{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/status> "deferred" . '
                f'?s a <{SCHEMA}Action> }} '
                f'BIND({json.dumps(graph)} AS ?graph) }}'
            )
            for predicate in (SCHEMA + "scheduledTime", SEEDS + "ontology/deferUntil"):
                branches.append(
                    f'{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/status> "open" ; '
                    f'{_iri(predicate)} ?date . ?s a <{SCHEMA}Action> }} '
                    f'BIND({json.dumps(graph)} AS ?graph) }}'
                )
        if include_asks:
            # One notes scan per (graph, status) selects both asks (open, blocked,
            # in_progress) and resume_when gates (open, blocked). Scanning the same
            # notes twice cost about 3.6 of the 27.8 s budget (aegis-zknv).
            for graph in graphs:
                for status in ("open", "blocked", "in_progress"):
                    test = " || ".join(f'CONTAINS(?markerNotes, "{marker}")' for marker in ask_markers)
                    if status != "in_progress":
                        test += ' || CONTAINS(?markerNotes, "resume_when:")'
                    branches.append(
                        f'{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/status> {json.dumps(status)} ; '
                        f'<{SEEDS}ontology/notes> ?markerNotes . '
                        f'FILTER({test}) ?s a <{SCHEMA}Action> }} '
                        f'BIND({json.dumps(graph)} AS ?graph) }}')
        if target_ids is not None:
            if not target_ids or len(target_ids) > 25:
                raise ValueError("gate target batch must contain 1..25 IDs")
            branches = []
            for identifier in target_ids:
                if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier):
                    raise ValueError("invalid gate target ID")
                subject = SEEDS + "item/" + quote(identifier, safe="")
                for graph in graphs:
                    branches.append(f'{{ GRAPH {_iri(graph)} {{ {_iri(subject)} a <{SCHEMA}Action> }} '
                                    f'BIND({_iri(subject)} AS ?s) BIND({json.dumps(graph)} AS ?graph) }}')
        # The unscoped 16-arm UNION exhausted the server execution budget
        # (aegis-9lb). Keep each clause unchanged but execute it separately.
        # Exact-ID gate reads retain their bounded batch. A failed branch must
        # refuse the whole read; never hydrate a partially collected candidate set.
        groups = [branches] if target_ids is not None else [[branch] for branch in branches]
        candidates = []
        for group in groups:
            trace["queries"] += 1
            remaining = 10000 - len(candidates)
            # Busy ends this sweep. The background gate owns the cooldown,
            # and only a changed snapshot warrants restarting the projection.
            rows = _query(
                proof, "SELECT (STR(?s) AS ?subject) ?graph WHERE { "
                + " UNION ".join(group) + f" }} LIMIT {remaining}", left("candidate"))["rows"]
            if time.monotonic() >= deadline:
                raise ValueError("deferral candidate time budget reached")
            candidates.extend(rows)
            if len(candidates) >= 10000:
                raise ValueError("deferral candidate budget reached")
        selected = {}
        for row in candidates:
            subject, graph = row.get("subject"), row.get("graph")
            if (not isinstance(subject, str) or not subject.startswith(SEEDS + "item/")
                    or graph not in graphs):
                raise ValueError("invalid deferral candidate")
            if subject in selected and selected[subject] != graph:
                raise ValueError("deferral candidate shadows another graph")
            selected[subject] = graph
        finish("select", "project")
        grouped = {subject: {"labels": [], "notes": None, "assignee": None,
                             "defer_until": None} for subject in selected}
        pairs = list(selected.items())
        total = 0
        for offset in range(0, len(pairs), DEFERRED_FIELD_BATCH):
            batch = pairs[offset:offset + DEFERRED_FIELD_BATCH]
            # The server may still refuse this batch's structural cost (a lower
            # limit, more fields). Halve only that explicit refusal; retain
            # both graphs and every field.
            trace["batches"] += 1
            wire = _deferred_field_rows(proof, batch, graphs, fields, left("field"))
            total += len(wire)
            if len(wire) >= 10000 or total >= 100000:
                raise ValueError("deferral field budget reached")
            expected = dict(batch)
            seen = set()
            for field in wire:
                subject, graph, predicate, value = (
                    field.get(k) for k in ("subject", "graph", "predicate", "value"))
                if (subject not in expected or graph != expected[subject]
                        or predicate not in fields):
                    raise ValueError("invalid or shadowed deferral field")
                key = fields[predicate]
                if isinstance(value, dict):
                    # due_at is an xsd:dateTime like the plate reader's (aegis-qc2):
                    # without it, one item with a due date made every deferral
                    # read refuse, so the deferral sweep never produced a summary.
                    if set(value) != {"datatype", "value"} or key not in (
                            "created_at", "updated_at", "defer_until", "due_at"):
                        raise ValueError(f"unsupported typed deferral field: {key} "
                                         f"({value.get('datatype')!s:.80})")
                    value = value["value"]
                if key == "assignee" and isinstance(value, str) and value.startswith(SEEDS + "principal/"):
                    from urllib.parse import unquote
                    value = unquote(value[len(SEEDS + "principal/"):])
                row = grouped[subject]
                if key == "labels":
                    if not isinstance(value, str):
                        raise ValueError("invalid deferral label")
                    if value not in row[key]:
                        row[key].append(value)
                else:
                    if (subject, key) in seen and row[key] != value:
                        raise ValueError("ambiguous deferral field")
                    seen.add((subject, key))
                    row[key] = value
        finish("project", "certify")
        seeds_read_cache.certify_projection(
            proof.quipu_url, graphs, set(selected), DEFERRED_MEMBERSHIP,
            left("certification"), urlopen)
        finish("certify", "validate")
        statuses = (("closed", "tombstone", "deferred", "open", "blocked", "in_progress", *REVIEW_WAITS)
                    if target_ids is not None else
                    ("deferred", "open", "blocked", "in_progress") if include_asks else
                    ("deferred", "open"))
        for subject, row in grouped.items():
            if (not all(isinstance(row.get(k), str) for k in ("id", "title", "created_at", "status"))
                    or not row["id"] or subject != SEEDS + "item/" + quote(row["id"], safe="")
                    or type(row.get("priority")) is not int or not 0 <= row["priority"] <= 4
                    or row["status"] not in statuses
                    or (target_ids is None and row["status"] != "deferred" and row["defer_until"] is None
                        and not (include_asks and any(marker in (row["notes"] or "")
                                                     for marker in (*ask_markers, "resume_when:"))))
                    or any(row[k] is not None and not isinstance(row[k], str)
                           for k in ("notes", "assignee", "defer_until"))):
                raise ValueError("incomplete or changed deferral candidate")
            row["labels"].sort()
        def ranking(row):
            return row["priority"], row["created_at"], row["id"]
        rows = [row for status in statuses
                for row in sorted(grouped.values(), key=ranking) if row["status"] == status]
        return Answer.complete_read(rows, how=f"{how}; {timings()}")
    except seeds_read_cache.WatermarkMoved:
        raise  # Restart all candidates and fields, never just the changed query.
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        # Name the phase that was running and what each finished phase spent,
        # so a blind sweep's log says where the budget went.
        if trace["phase"] in ("select", "project", "certify"):
            trace[trace["phase"]] = time.monotonic() - mark[0]
        return Answer.capped([], how=how, caveat=(
            f"deferral candidates unreadable: {error} "
            f"[failed in {trace['phase']}; {timings()}]"))


@declared_read_operation("unassigned-counts")
def unassigned_counts(proof, *, timeout: int = 30) -> tuple[int, int]:
    """Exact open/unassigned counts without fetching any issue payload."""
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    counts = []
    for top in (False, True):
        branches = []
        for graph in graphs:
            priority = (
                f"?s <{SEEDS}ontology/priority> ?priority . FILTER(?priority <= 1) "
                if top
                else ""
            )
            branches.append(
                f'{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/status> "open" ; '
                f"a <{SCHEMA}Action> . FILTER NOT EXISTS {{ ?s <{SCHEMA}agent> ?owner . "
                'FILTER(STR(?owner) != "") } '
                f'FILTER NOT EXISTS {{ ?s <{SCHEMA}keywords> "decision-needed" }} '
                + ask_record_filter() + ops_record_filter() + priority + "} }"
            )
        query = (
            "SELECT (COUNT(DISTINCT ?s) AS ?n) WHERE { "
            + " UNION ".join(branches)
            + " }"
        )
        rows = _query(proof, query, timeout)["rows"]
        if len(rows) != 1 or type(rows[0].get("n")) is not int or rows[0]["n"] < 0:
            raise ValueError("unassigned count unreadable")
        counts.append(rows[0]["n"])
    if counts[1] > counts[0]:
        raise ValueError("unassigned counts changed during observation")
    return tuple(counts)


def _external_state_ready(value, now: str, *, edges=(), identifier=None) -> bool:
    """Validate the supported Seeds ledger before computing gate readiness."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate external metadata key')
            result[key] = value
        return result

    def uint(value):
        return type(value) is int and 0 <= value <= 2**64 - 1

    def optional_text(value):
        return value is None or isinstance(value, str)

    def instant(value):
        # Support canonical dates and UTC instants only. Other XSD encodings
        # need a matching parser, not a guess that the gate has lapsed.
        if not isinstance(value, str) or not re.fullmatch(
                r'\d{4}-\d\d-\d\d(?:T\d\d:\d\d:\d\d(?:\.\d*[1-9])?Z)?', value):
            return False
        datetime.fromisoformat(value.replace('Z', '+00:00'))
        return True

    try:
        if not isinstance(value, str) or len(value.encode("utf-8")) > 65_536:
            return False
        ledger = json.loads(value, object_pairs_hook=unique_object)
        if (not isinstance(ledger, dict) or type(ledger.get("version")) is not int
                or ledger["version"] != 1
                or set(ledger) - {"version", "blockers", "managed_status", "generation", "events", "gates"}
                or type(ledger.get("managed_status")) is not bool
                or not uint(ledger.get("generation"))
                or not isinstance(ledger.get("events"), list)
                or not isinstance(ledger.get("blockers"), dict)
                or not isinstance(ledger.get("gates", []), list)):
            return False
        if set(edges) != set(ledger['blockers']):
            return False
        for iri, blocker in ledger['blockers'].items():
            _iri(iri)
            if (not isinstance(blocker, dict)
                    or set(blocker) - {'iri', 'graph', 'ask', 'condition', 'state',
                                      'observed_at', 'actor', 'created_at'}
                    or blocker.get('iri') != iri
                    or not isinstance(blocker.get('ask'), str)
                    or len(blocker['ask'].encode('utf-8')) > 16_384
                    or not all(isinstance(blocker.get(k), str) for k in ('condition', 'actor', 'created_at'))
                    or not optional_text(blocker.get('observed_at'))
                    or not optional_text(blocker.get('graph'))
                    or blocker.get('state') != 'done'):
                return False
            if blocker.get('graph') is not None:
                _iri(blocker['graph'])
        event_ids = set()
        for event in ledger['events']:
            if (not isinstance(event, dict)
                    or set(event) - {'event_id', 'issue_id', 'assignee', 'ready_generation', 'observed_at', 'receipt'}
                    or not isinstance(event.get('event_id'), str)
                    or event.get('issue_id') != identifier
                    or not uint(event.get('ready_generation'))
                    or event['ready_generation'] > ledger['generation']
                    or not isinstance(event.get('observed_at'), str)
                    or not optional_text(event.get('assignee'))
                    or not optional_text(event.get('receipt'))
                    or event['event_id'] != f"seeds:unlock:{identifier}:{event['ready_generation']}"
                    or event['event_id'] in event_ids):
                return False
            event_ids.add(event['event_id'])
        for gate in ledger.get("gates", []):
            if (not isinstance(gate, dict)
                    or set(gate) - {"who", "reason", "recheck_at", "actor", "created_at", "lapse_generation"}
                    or not isinstance(gate.get("actor"), str)
                    or not isinstance(gate.get("created_at"), str)):
                return False
            lapse = gate.get('lapse_generation')
            if lapse is not None and (not uint(lapse) or lapse > ledger['generation']):
                return False
            due = gate.get("recheck_at")
            if (not instant(due)
                    or not isinstance(gate.get("who"), str) or not gate["who"].strip()
                    or not isinstance(gate.get("reason"), str) or not gate["reason"].strip()
                    or due > now):
                return False
        return True
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False


@declared_read_operation("unlock-ledgers")
def unlocks_idle(proof, *, timeout: int) -> bool:
    """Skip producer work only with complete, already settled gate ledgers.

    Even after ACK, Seeds reconciliation hydrates every historical gate item.
    External conditions can change independently, so leave them to Seeds.
    """
    branches = [
        f"{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/{predicate}> ?{value} }} }}"
        for graph in (proof.graph, proof.graph + "#seeds-ephemeral")
        for predicate, value in (("externalBlockerState", "ledger"), ("externalBlockedOn", "edge"))
    ]
    query = "SELECT ?s ?ledger ?edge WHERE { " + " UNION ".join(branches) + " } LIMIT 1000"
    rows = _query(proof, query, timeout)["rows"]
    if len(rows) >= 1000:
        return False
    seen = set()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for row in rows:
        subject = row.get("s")
        if (not isinstance(subject, str) or not subject.startswith(SEEDS + "item/")
                or subject in seen or row.get("edge") is not None):
            return False
        seen.add(subject)
        identifier = unquote(subject.removeprefix(SEEDS + "item/"))
        if not _external_state_ready(row.get("ledger"), now, identifier=identifier):
            return False
        ledger = json.loads(row["ledger"])
        if not ledger.get("gates") or any(not event.get("receipt") for event in ledger["events"]):
            return False
        # A previous unlock receipt cannot settle a later lapse on a reopened item.
        settled = {event["ready_generation"] for event in ledger["events"]}
        if any(not gate.get("lapse_generation") or gate["lapse_generation"] not in settled
               for gate in ledger["gates"]):
            return False
    return True


def readiness_evidence():
    """What unblocked_ids asks for, as extra arms of one owner field read.

    A cycle that skips held work must know which queued item is runnable. The
    separate readiness query would charge that pane one more store request than
    its neighbours, so the resume read carries the evidence itself. The edge arm
    keeps a literal in the IRI position distinct: "" never matches a ledger key.
    """
    return {
        SEEDS + "ontology/openBlocker": ("open_blockers",
            blocked_on_pattern("?s", "?blocker")
            + f"?blocker <{SEEDS}ontology/status> ?value . "
            'FILTER(?value != "closed" && ?value != "tombstone")'),
        SEEDS + "ontology/externalBlockedOn": ("external_edges",
            f"?s <{SEEDS}ontology/externalBlockedOn> ?edge . "
            'BIND(IF(isIRI(?edge), STR(?edge), "") AS ?value)'),
    }


def _evidence_ready(row) -> bool:
    """unblocked_ids' verdict from readiness_evidence; consumes that evidence."""
    from .plate_capacity import _utcnow
    blockers, edges = row.pop("open_blockers", None), row.pop("external_edges", set())
    state = row.get("external_blocker_state")
    if blockers or (state is None and edges):
        return False
    now = _utcnow().isoformat().replace("+00:00", "Z")
    return state is None or _external_state_ready(state, now, edges=edges, identifier=row["id"])


@declared_read_operation("capacity-waiting")
def external_blocked_ids(proof, owner: str | None, rows: list[dict], *, timeout: int = 30) -> set[str]:
    """Positive witnesses of open blockers outside this owner's plate.

    Only explicit blocks edges and known nonterminal statuses count. Missing
    targets/statuses remain counted work. DISTINCT bounds output by the input
    IDs, independently of the number of blocking edges. No absence is promoted
    into an external wait.
    """
    result = set()
    for offset in range(0, len(rows), 125):
        chunk = rows[offset:offset + 125]
        expected = {r['id'] for r in chunk}
        values = []
        for row in chunk:
            name = owner if owner is not None else row.get('assignee')
            if not isinstance(name, str) or not name.strip():
                raise ValueError('external blocker owner UNKNOWN')
            short = name.rstrip('/').rsplit('/', 1)[-1]
            spellings = [name, short, SEEDS + 'principal/' + quote(name, safe=''),
                         SEEDS + 'principal/' + quote(short, safe='')]
            values.append('(' + _iri(SEEDS + 'item/' + quote(row['id'], safe=''))
                          + ' ' + ' '.join(json.dumps(n) for n in spellings) + ')')
        bindings = ' '.join(values)
        branches = []
        for graph in (proof.graph, proof.graph + '#seeds-ephemeral'):
            branches.append(
                '{ GRAPH ' + _iri(graph) + ' { VALUES (?s ?own ?short ?principal ?shortPrincipal) { ' + bindings + ' } '
                f'?s a <{SCHEMA}Action> ; <{SCHEMA}identifier> ?id . '
                + blocked_on_pattern('?s', '?blocker')
                + f'?blocker a <{SCHEMA}Action> ; <{SEEDS}ontology/status> ?bs . '
                + f'FILTER(?bs IN ({",".join(map(json.dumps, NONTERMINAL))})) '
                + 'FILTER NOT EXISTS { '
                + f'?blocker <{SEEDS}ontology/status> ?otherStatus . FILTER(?otherStatus != ?bs) '
                + '} '
                + 'FILTER NOT EXISTS { '
                + f'?blocker <{SCHEMA}agent> ?bo . FILTER(STR(?bo) IN (?own,?short,?principal,?shortPrincipal)) '
                + '} } }')
        wire = _query(proof, 'SELECT DISTINCT ?id WHERE { ' + ' UNION '.join(branches)
                      + ' } LIMIT 126', timeout)['rows']
        if len(wire) > len(expected) or any(r.get('id') not in expected for r in wire):
            raise ValueError('invalid external blocker evidence')
        result.update(r['id'] for r in wire)
    return result


@declared_read_operation("unblocked-ids")
def unblocked_ids(proof, rows: list[dict], *, timeout: int = 30) -> set[str]:
    """SDK-native readiness test on already projected IDs, in bounded batches.

    As in sd ready, an absent blocker status is not an open blocker. Only the
    native blocks predicate participates; related/parent links do not gate it.
    """
    result = set()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    # A correlated NOT EXISTS costs seconds per batch on a real board (61gx).
    # Return eligibility and active-blocker evidence in one observation instead.
    # Two evidence branches share the former 250-subject VALUES budget.
    batch_size = 250 // 2
    for offset in range(0, len(rows), batch_size):
        chunk = rows[offset : offset + batch_size]
        expected = {row["id"] for row in chunk}
        branches = []
        for graph in graphs:
            for state in dict.fromkeys(row["status"] for row in chunk):
                bindings = " ".join(
                    _iri(SEEDS + "item/" + quote(row["id"], safe=""))
                    for row in chunk if row["status"] == state)
                candidate = (
                    f"VALUES ?s {{ {bindings} }} "
                    f"?s <{SEEDS}ontology/status> {json.dumps(state)} ; "
                    f"a <{SCHEMA}Action> ; <{SCHEMA}identifier> ?id . ")
                blocker = (
                    blocked_on_pattern("?s", "?blocker") +
                    f"?blocker <{SEEDS}ontology/status> ?bs . "
                    'FILTER(?bs != "closed" && ?bs != "tombstone") ')
                for evidence, extra in (("eligible", ""), ("blocked", blocker)):
                    branches.append(
                        f"{{ GRAPH {_iri(graph)} {{ {candidate}{extra} "
                        f"OPTIONAL {{ ?s <{SEEDS}ontology/externalBlockerState> ?externalState }} "
                        f"OPTIONAL {{ ?s <{SEEDS}ontology/externalBlockedOn> ?externalEdge . "
                        "BIND(isIRI(?externalEdge) AS ?externalEdgeIsIri) } } "
                        f"BIND({json.dumps(graph)} AS ?graph) "
                        f"BIND({json.dumps(evidence)} AS ?evidence) }}")
        query = "SELECT DISTINCT ?id ?graph ?evidence ?externalState ?externalEdge ?externalEdgeIsIri WHERE { " + " UNION ".join(branches) + " } LIMIT 1000"
        wire = _query(proof, query, timeout)["rows"]
        if len(wire) >= 1000 or any(
            not isinstance(r.get("id"), str) or r["id"] not in expected
            or r.get("graph") not in graphs
            or r.get("evidence") not in ("eligible", "blocked") for r in wire
        ):
            raise ValueError("invalid readiness response")
        eligible = {(r["graph"], r["id"]) for r in wire if r["evidence"] == "eligible"}
        blocked = {(r["graph"], r["id"]) for r in wire if r["evidence"] == "blocked"}
        declarations, edges, malformed_edges = {}, {}, set()
        for row in wire:
            key = (row['graph'], row['id'])
            if 'externalState' in row:
                declarations.setdefault(key, set()).add(row['externalState'])
            if 'externalEdge' in row:
                edge = row['externalEdge']
                if not isinstance(edge, str) or row.get('externalEdgeIsIri') is not True:
                    malformed_edges.add(key)
                else:
                    edges.setdefault(key, set()).add(edge)
        # Evidence branches may repeat a declaration/edge. Aggregate the
        # complete bounded graph/item set before comparing with ledger keys.
        for key in eligible:
            states = declarations.get(key, set())
            if key in malformed_edges or len(states) > 1:
                blocked.add(key)
            elif states:
                if not _external_state_ready(next(iter(states)), now,
                                             edges=edges.get(key, set()), identifier=key[1]):
                    blocked.add(key)
            elif edges.get(key):
                blocked.add(key)
        if not blocked <= eligible:
            raise ValueError("invalid readiness evidence")
        # A blocker in another graph must not suppress an eligible observation.
        result.update(identifier for _, identifier in eligible - blocked)
    return result


@declared_read_operation("ready-count")
def ready_count(proof, *, timeout: int = 30, now=None) -> int:
    """Count ready work, excluding message titles before metadata hydration.

    Mail cannot justify crew growth. Use the same title markers as plates;
    labels alone never turn an actual work item into a message.
    """
    now = datetime.now(timezone.utc) if now is None else now
    branches = []
    graphs = (proof.graph, proof.graph + "#seeds-ephemeral")
    for graph in graphs:
        branches.append(
            f'{{ GRAPH {_iri(graph)} {{ ?s <{SEEDS}ontology/status> "open" ; '
            f'a <{SCHEMA}Action> ; <{SCHEMA}identifier> ?id . '
            f'OPTIONAL {{ ?s <{SCHEMA}scheduledTime> ?due }} '
            f'OPTIONAL {{ ?s <{SEEDS}ontology/deferUntil> ?legacy_due }} '
            + message_record_filter() + ask_record_filter() + ops_record_filter() +
            'FILTER NOT EXISTS { ' + blocked_on_pattern('?s', '?blocker') +
            f'?blocker <{SEEDS}ontology/status> ?bs . ?s a <{SCHEMA}Action> . '
            'FILTER(?bs != "closed" && ?bs != "tombstone") } } '
            f'BIND({json.dumps(graph)} AS ?graph) }}'
        )
    query = 'SELECT (STR(?s) AS ?subject) ?graph ?id ?due ?legacy_due WHERE { '
    query += ' UNION '.join(branches) + ' } LIMIT 10000'
    rows = _query(proof, query, timeout)["rows"]
    if len(rows) >= 10000:
        raise ValueError("ready count metadata budget reached")
    seen = {}
    for row in rows:
        identifier, graph = row.get("id"), row.get("graph")
        if (not isinstance(identifier, str) or not identifier.strip()
                or graph not in graphs
                or row.get("subject") != SEEDS + "item/" + quote(identifier, safe="")):
            raise ValueError("invalid ready count candidate")
        dates = []
        for field in ("due", "legacy_due"):
            value = row.get(field)
            if isinstance(value, dict):
                if set(value) != {"datatype", "value"}:
                    raise ValueError("invalid deferral date")
                value = value["value"]
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError("invalid deferral date")
                date = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if date.tzinfo is None:
                    raise ValueError("deferral date lacks timezone")
                dates.append(date)
        if len(set(dates)) > 1:
            raise ValueError("ambiguous deferral dates")
        observation = (graph, dates[0] if dates else None)
        if identifier in seen and seen[identifier] != observation:
            raise ValueError("ambiguous ready count candidate")
        seen[identifier] = observation
    return sum(date is None or date <= now for _, date in seen.values())


@declared_read_operation("due-rows")
def due_rows(proof, *, timeout=30) -> Answer[list[dict]]:
    """Only active due-bearing rows and reminder fields, never full hydration."""
    how = "Seeds due-bearing active fields, shared+ephemeral, maximum2000 rows"
    try:
        branches = []
        for graph in (proof.graph, proof.graph + "#seeds-ephemeral"):
            for status in ("open", "in_progress", "blocked"):
                branches.append(
                    f'{{ GRAPH {_iri(graph)} {{ ?s a <{SCHEMA}Action> ; '
                    f'<{SCHEMA}identifier> ?id ; <{SCHEMA}name> ?title ; '
                    f'<{SEEDS}ontology/status> {json.dumps(status)} ; '
                    '<http://www.w3.org/2002/12/cal/ical#due> ?due . '
                    f'OPTIONAL {{ ?s <{SCHEMA}agent> ?assignee }} '
                    f'OPTIONAL {{ ?s <{SCHEMA}keywords> ?label }} }} '
                    f'BIND({json.dumps(status)} AS ?status) '
                    f'BIND({json.dumps(graph)} AS ?graph) }}')
        wire = _query(proof, "SELECT (STR(?s) AS ?subject) ?graph ?id ?title ?status ?due ?assignee ?label WHERE { "
                      + " UNION ".join(branches) + " } LIMIT 2000", timeout)["rows"]
        if len(wire) >= 2000:
            raise ValueError("due candidate budget reached")
        grouped = {}
        for item in wire:
            due = item.get("due")
            if isinstance(due, dict) and set(due) == {"datatype", "value"}:
                due = due["value"]
            if not all(isinstance(item.get(k),str) and item[k] for k in ("graph","id","title","status")) or not isinstance(due,str):
                raise ValueError("incomplete due row")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", item["id"]):
                raise ValueError("invalid due identifier")
            if (item["graph"] not in (proof.graph, proof.graph + "#seeds-ephemeral")
                    or item.get("subject") != SEEDS + "item/" + quote(item["id"], safe="")):
                raise ValueError("invalid due subject or graph")
            assignee = item.get("assignee")
            if isinstance(assignee,str) and assignee.startswith(SEEDS + "principal/"):
                from urllib.parse import unquote
                assignee = unquote(assignee[len(SEEDS + "principal/"):])
            if assignee is not None and not isinstance(assignee,str):
                raise ValueError("invalid due owner")
            row = {"id":item["id"],"title":item["title"],"status":item["status"],
                   "due_at":due,"assignee":assignee,"graph":item["graph"]}
            previous = grouped.setdefault(row["id"], {**row,"labels":[]})
            if any(previous[k] != value for k,value in row.items()):
                raise ValueError("conflicting or shadowed due row")
            if item.get("label") is not None:
                if not isinstance(item["label"],str):
                    raise ValueError("invalid due label")
                previous["labels"].append(item["label"])
        return Answer.complete_read(list(grouped.values()),how=how)
    except Exception as error:
        cause = type(error).__name__
        if isinstance(error, HTTPError) and type(error.code) is int and 400 <= error.code <= 599:
            cause += f":{error.code}"
        return Answer.capped([],how=how,caveat=f"due projection UNKNOWN: {cause}")
