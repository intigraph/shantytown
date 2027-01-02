"""Read-only known-item fields: complete evidence, no hydration fallback."""
import json
from argparse import Namespace
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from shantytown import seeds_item, work_item
from shantytown.sd import SdTracker, StoreProof

GRAPH = "https://seeds.local/project/test"
SUBJECT = "https://seeds.local/item/test-one"


def rows(subject=SUBJECT, graph=GRAPH, **fields):
    values = {seeds_item.TYPE: seeds_item.SCHEMA + "Action",
              seeds_item.SCHEMA + "identifier": subject.rsplit("/", 1)[-1],
              seeds_item.SCHEMA + "name": "positive item",
              seeds_item.SEEDS + "ontology/status": "open",
              seeds_item.SEEDS + "ontology/priority": "0"}
    values.update(fields)
    return [{"graph": graph, "s": subject, "p": p, "o": o,
             "kind": ("iri" if p == seeds_item.TYPE or p in seeds_item.EDGES
                      or (p == seeds_item.SCHEMA + "agent" and o.startswith(seeds_item.SEEDS + "principal/"))
                      else seeds_item.XSD + ("integer" if p.endswith("/priority") else "string"))}
            for p, o in values.items()]


def tracker(monkeypatch, payload):
    value = SdTracker(quipu="https://knowledge.example", prefix="test")
    value._proof = StoreProof("--quipu", None, value.quipu, "test", GRAPH)
    value._native_projection = True
    monkeypatch.setattr(value, "prove_store", lambda: value._proof)
    calls = []
    def query(proof, text, timeout, *, verbose=False):
        assert verbose is True
        calls.append(text)
        return {"rows": payload}
    monkeypatch.setattr(seeds_item, "_query", query)
    monkeypatch.setattr(value, "get", lambda _: pytest.fail("native display hydrated SDK show"))
    return value, calls


def test_all_display_fields_and_dependency_classification(monkeypatch):
    source = rows(**{
        seeds_item.SCHEMA + "agent": seeds_item.SEEDS + "principal/crew%2Fwu",
        seeds_item.SCHEMA + "description": "body preserved",
        seeds_item.SEEDS + "ontology/notes": "resume condition",
        seeds_item.SCHEMA + "scheduledTime": "2026-10-13T00:00:00Z",
        seeds_item.SCHEMA + "result": "retained reason",
        seeds_item.SCHEMA + "dateModified": "2026-10-12T00:00:00Z",
        seeds_item.SCHEMA + "keywords": "blocked:external",
    })
    for target in ("open", "closed", "missing", "tombstone"):
        uri = seeds_item.SEEDS + "item/test-" + target
        source.append({"graph": GRAPH, "s": SUBJECT, "p": seeds_item.BLOCKS, "o": uri, "kind": "iri"})
        if target != "missing":
            source.extend(rows(uri, **{seeds_item.SEEDS + "ontology/status": target}))
    value, calls = tracker(monkeypatch, source)
    result = asdict(seeds_item.read_item(value, "test-one"))
    assert result == {
        "id": "test-one", "title": "positive item", "status": "open",
        "assignee": "crew/wu", "priority": 0, "notes": "resume condition",
        "defer_until": "2026-10-13T00:00:00Z", "blocker_kind": "blocked:external",
        "open_blockers": ("test-missing", "test-open"),
        "unreadable_deps": 0, "description": "body preserved",
        "updated_at": "2026-10-12T00:00:00Z", "close_reason": "retained reason",
        "rank": None, "due_at": None, "created_at": None,
        "labels": ("blocked:external",), "revision": None, "agent_context": None, "lane": None,
        "issue_type": None, "unblocks": None, "default": None, "expires_at": None,
        "tx": None, "assignee_missing": False,
    }
    assert len(calls) == 1
    assert "LIMIT 10000" in calls[0] and "schema.org/parentItem" not in calls[0]


def test_ephemeral_item_and_cross_graph_blocker(monkeypatch):
    target = seeds_item.SEEDS + "item/test-blocker"
    source = rows(graph=GRAPH + "#seeds-ephemeral", **{seeds_item.BLOCKS: target})
    source += rows(target)
    value, _ = tracker(monkeypatch, source)
    assert seeds_item.read_item(value, "test-one").open_blockers == ("test-blocker",)


@pytest.mark.parametrize("lane", ["now", "next", "later", "triage", "icebox"])
def test_native_lanes_read_without_warning(monkeypatch, capsys, lane):
    value, _ = tracker(monkeypatch, rows(**{seeds_item.SEEDS + "ontology/lane": lane}))
    assert seeds_item.read_item(value, "test-one").lane == lane
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("lane,kind", [
    ("future-lane", seeds_item.XSD + "string"),
    ("now", seeds_item.XSD + "integer"),
    ("icebox", seeds_item.UNREPORTED),
])
def test_unreadable_lane_warns_once_and_preserves_item(monkeypatch, capsys, lane, kind):
    payload = rows(**{seeds_item.SEEDS + "ontology/lane": lane})
    payload[-1]["kind"] = kind
    value, _ = tracker(monkeypatch, payload + [payload[-1]])
    item = seeds_item.read_item(value, "test-one")
    assert item.lane is None
    assert item.title == "positive item" and item.status == "open"
    warning = capsys.readouterr().err
    assert len(warning.splitlines()) == 1
    assert "test-one" in warning and repr(lane) in warning and "UNKNOWN" in warning


@pytest.mark.parametrize("mutation", [
    lambda r: [],
    lambda r: r + rows(graph=GRAPH + "#seeds-ephemeral"),
    lambda r: r + [dict(r[-1], o="4")],
    lambda r: [dict(x, graph="urn:wrong") for x in r],
    lambda r: [dict(x, extra="unproven") for x in r],
    lambda r: [dict(x, o="wrong-id") if x["p"].endswith("identifier") else x for x in r],
    lambda r: [dict(x, o="unknown") if x["p"].endswith("status") else x for x in r],
    lambda r: [x for x in r if not x["p"].endswith("priority")],
    lambda r: [dict(x, o="false") if x["p"].endswith("priority") else x for x in r],
    lambda r: [dict(x, o="urn:foreign-type") if x["p"] == seeds_item.TYPE else x for x in r],
    lambda r: [dict(x, kind=seeds_item.XSD + "string") if x["p"].endswith("priority") else x for x in r],
    lambda r: [dict(x, kind="iri") if x["p"].endswith("name") else x for x in r],
    lambda r: r * 2000,
])
def test_unknown_or_capped_fields_refuse_without_hydration(monkeypatch, mutation):
    value, _ = tracker(monkeypatch, mutation(rows()))
    with pytest.raises((ValueError, LookupError)):
        seeds_item.read_item(value, "test-one")


def test_external_and_missing_markers_stay_unreadable(monkeypatch):
    uri = seeds_item.SEEDS + "item/test-placeholder"
    payload = rows(**{seeds_item.BLOCKS: uri}) + rows(uri, **{
        seeds_item.SEEDS + "ontology/status": "tombstone",
        seeds_item.SCHEMA + "name": "[missing issue: test-placeholder]",
    })
    value, _ = tracker(monkeypatch, payload)
    item = seeds_item.read_item(value, "test-one")
    assert item.open_blockers == () and item.unreadable_deps == 1


def test_legacy_observation_uses_exact_sdk(monkeypatch):
    value = SdTracker(quipu="https://knowledge.example", prefix="test")
    expected = SimpleNamespace(id="test-one")
    monkeypatch.setattr(value, "_use_remote_projection", lambda: False)
    calls = []
    monkeypatch.setattr(value, "get", lambda identifier: calls.append(identifier) or expected)
    assert seeds_item.read_item(value, "test-one") is expected
    assert calls == ["test-one"]


@pytest.mark.parametrize("identifier", ["", "../test", "bad/id", "bad id"])
def test_invalid_id_refuses_before_format_or_transport(monkeypatch, identifier):
    value = SdTracker(quipu="https://knowledge.example", prefix="test")
    monkeypatch.setattr(value, "_use_remote_projection", lambda: pytest.fail("invalid ID reached transport"))
    with pytest.raises(ValueError):
        seeds_item.read_item(value, identifier)


def test_mutation_precondition_and_readback_remain_full_sdk(monkeypatch):
    value = SdTracker(quipu="https://knowledge.example", prefix="test")
    calls = []
    from shantytown.protocols import WorkItem
    current = [WorkItem(id="test-one")]
    monkeypatch.setattr(seeds_item, "read_item", lambda *_: pytest.fail("mutation used display projection"))
    monkeypatch.setattr(value, "get", lambda identifier: calls.append(("get", identifier)) or current[0])
    def update(identifier, **fields):
        calls.append(("update", identifier, fields))
        current[0] = WorkItem(id=identifier, status=fields["status"])
    monkeypatch.setattr(value, "update", update)
    result = work_item.command(Namespace(item="test-one", item_action="update", status="in_progress",
                                        assignee=None, priority=None, description_file=None,
                                        notes_file=None, dry_run=False), value)
    assert result["result"] == "verified"
    assert calls == [("get", "test-one"), ("update", "test-one", {"status": "in_progress"}),
                     ("get", "test-one")]


@pytest.mark.parametrize("response", [
    {"count": 0, "rows": rows(), "truncated": False},
    {"count": 5, "rows": rows(), "truncated": True},
    {"count": 5, "rows": rows()},
    {"count": 0, "rows": [], "truncated": False},
    [],
])
def test_actual_wire_guard_refuses_bad_envelopes_without_sdk(monkeypatch, response):
    from shantytown import seeds_plate
    value = SdTracker(quipu="https://knowledge.example", prefix="test")
    proof = StoreProof("--quipu", None, value.quipu, "test", GRAPH)
    monkeypatch.setattr(value, "prove_store", lambda: proof)
    value._native_projection = True
    monkeypatch.setattr(value, "get", lambda _: pytest.fail("wire failure hydrated SDK"))
    class Wire:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, _): return json.dumps(response).encode()
    monkeypatch.setattr(seeds_plate, "urlopen", lambda *_, **__: Wire())
    with pytest.raises((ValueError, TypeError, LookupError)):
        seeds_item.read_item(value, "test-one")


def test_unproven_format_refuses_without_fallback(monkeypatch):
    from shantytown import seeds_plate
    value = SdTracker(quipu="https://knowledge.example", prefix="test")
    proof = StoreProof("--quipu", None, value.quipu, "test", GRAPH)
    monkeypatch.setattr(value, "prove_store", lambda: proof)
    monkeypatch.setattr(value, "get", lambda _: pytest.fail("unknown schema hydrated SDK"))
    def fail(*_): raise ValueError("format unproven")
    monkeypatch.setattr(seeds_plate, "_query", fail)
    with pytest.raises(RuntimeError, match="format unproven"):
        seeds_item.read_item(value, "test-one")


@pytest.mark.parametrize("value,expected", [
    ("2026-10-12T00:00:00+00:00", "2026-10-12T00:00:00Z"),
    ("2026-10-12T00:00:00.123456789+01:00", "2026-10-12T00:00:00.123456789+01:00"),
    ("2026-10-12T00:00:00.100Z", "2026-10-12T00:00:00.1Z"),
    ("2026-10-12T24:00:00.000+00:00", "2026-10-13T00:00:00Z"),
    ("2026-10-12", "2026-10-12"),
    ("2026-10-12+00:00", "2026-10-12Z"),
    ("not a time", "not a time"),
])
def test_sdk_time_spelling_retains_precision(value, expected):
    assert seeds_item._time(value) == expected


def test_literal_uri_assignee_is_not_decoded_as_a_principal(monkeypatch):
    payload = rows()
    literal = seeds_item.SEEDS + "principal/crew%2Fwu"
    payload.append({"graph": GRAPH, "s": SUBJECT, "p": seeds_item.SCHEMA + "agent",
                    "o": literal, "kind": seeds_item.XSD + "string"})
    value, _ = tracker(monkeypatch, payload)
    assert seeds_item.read_item(value, "test-one").assignee == literal


# aegis-bug: aegis-l42's date-only scheduledTime. The deployed Quipu returns an
# UNBOUND DATATYPE() for an xsd:date literal, which dropped `kind` from the row and
# refused the whole item as "item field row unreadable" with no field named.
SCHEDULED = seeds_item.SCHEMA + "scheduledTime"


def test_date_only_scheduled_time_reads(monkeypatch):
    payload = rows(**{SCHEDULED: "2026-10-14"})
    payload = [dict(x, kind=seeds_item.XSD + "date") if x["p"] == SCHEDULED else x
               for x in payload]
    value, _ = tracker(monkeypatch, payload)
    assert seeds_item.read_item(value, "test-one").defer_until == "2026-10-14"


def test_a_row_without_kind_names_its_predicate(monkeypatch):
    payload = [{k: v for k, v in x.items() if k != "kind"} if x["p"] == SCHEDULED else x
               for x in rows(**{SCHEDULED: "2026-10-14"})]
    value, _ = tracker(monkeypatch, payload)
    with pytest.raises(ValueError, match=f"{SCHEDULED} lacks kind"):
        seeds_item.read_item(value, "test-one")


def test_an_unreported_type_names_its_field_and_is_not_guessed(monkeypatch):
    payload = [dict(x, kind=seeds_item.UNREPORTED) if x["p"] == SCHEDULED else x
               for x in rows(**{SCHEDULED: "2026-10-14"})]
    value, _ = tracker(monkeypatch, payload)
    with pytest.raises(ValueError, match=f"{SCHEDULED} has a type the store did not report"):
        seeds_item.read_item(value, "test-one")


def test_query_proves_the_date_type_instead_of_dropping_kind():
    text = seeds_item._fields_query((GRAPH,), SUBJECT)
    assert f"STRDT(STR(?value), <{seeds_item.XSD}date>)" in text
    assert f'"{seeds_item.UNREPORTED}"' in text and "COALESCE(" in text


def test_exact_item_preserves_rank_and_deadline_fields(monkeypatch):
    source = rows(**{seeds_item.SEEDS + "ontology/rank": "1.000000001",
                     "http://www.w3.org/2002/12/cal/ical#due": "2026-10-31T00:00:00Z",
                     seeds_item.SCHEMA + "dateCreated": "2026-01-01T00:00:00Z"})
    value, calls = tracker(monkeypatch, source)
    item = seeds_item.read_item(value, "test-one")
    assert (item.rank, item.due_at, item.created_at) == (
        "1.000000001", "2026-10-31T00:00:00Z", "2026-01-01T00:00:00Z")
    assert len(calls) == 1
    assert seeds_item.SEEDS + "ontology/rank" in calls[0]


@pytest.mark.parametrize("rank", ["NaN", "1e2", "1.0000000001"])
def test_exact_item_refuses_malformed_rank(monkeypatch, rank):
    value, _ = tracker(monkeypatch, rows(**{seeds_item.SEEDS + "ontology/rank": rank}))
    with pytest.raises(ValueError):
        seeds_item.read_item(value, "test-one")


def test_native_revision_is_preserved_in_the_same_bounded_read(monkeypatch):
    payload = rows()
    payload.append({'graph': GRAPH, 's': SUBJECT, 'p': seeds_item.SCHEMA + 'version',
                    'o': '7', 'kind': seeds_item.XSD + 'integer'})
    value, calls = tracker(monkeypatch, payload)
    item = seeds_item.read_item(value, 'test-one')
    assert item.revision == 7
    assert len(calls) == 1 and seeds_item.SCHEMA + 'version' in calls[0]


@pytest.mark.parametrize('text,kind', [('0', 'integer'), ('-1', 'integer'),
    ('18446744073709551616', 'integer'), ('7', 'string'), ('true', 'boolean'), ('1.5', 'integer')])
def test_native_revision_rejects_unproved_tokens(monkeypatch, text, kind):
    payload = rows()
    payload.append({'graph': GRAPH, 's': SUBJECT, 'p': seeds_item.SCHEMA + 'version',
                    'o': text, 'kind': seeds_item.XSD + kind})
    value, _ = tracker(monkeypatch, payload)
    with pytest.raises(ValueError, match='revision'):
        seeds_item.read_item(value, 'test-one')


def test_native_admission_context_is_preserved_for_dispatch(monkeypatch):
    from shantytown.inbox import is_deploy_operation
    context = json.dumps({"deploy_admission": {"phase": "prepared"}})
    value, _ = tracker(monkeypatch, rows(**{
        seeds_item.SEEDS + "ontology/agentContext": context,
    }))
    item = seeds_item.read_item(value, "test-one")
    assert item.agent_context == context
    assert is_deploy_operation(item)


@pytest.mark.parametrize('blocked_on', seeds_item.BLOCKED_ON)
def test_historical_and_published_blockers_keep_the_same_native_classification(monkeypatch, blocked_on):
    target = seeds_item.SEEDS + 'item/test-blocker'
    source = rows()
    source.append(dict(graph=GRAPH, s=SUBJECT, p=blocked_on, o=target, kind='iri'))
    source += rows(target)
    value, calls = tracker(monkeypatch, source)
    result = seeds_item.read_item(value, 'test-one')
    assert result.open_blockers == ('test-blocker',)
    assert all('<' + iri + '>' in calls[0] for iri in seeds_item.BLOCKED_ON)


OLD_NS = "https://old.example/quechua/ns#"
EPHEMERAL = GRAPH + "#seeds-ephemeral"


def _aliased(monkeypatch, aliases):
    from shantytown import config, operator_policy
    monkeypatch.setattr(operator_policy, "current",
                        lambda root=None: config.OperatorPolicy(vocabulary_aliases=aliases))


def _dotted_blocker(edge, item_graph, blocker_graph):
    # A child ID with a dot, still in progress: the shape of the blocker an
    # item showed in `sd dep list` while `st work item show` printed none.
    target = seeds_item.SEEDS + "item/test-epic.20"
    source = rows(graph=item_graph)
    source.append(dict(graph=item_graph, s=SUBJECT, p=edge, o=target, kind="iri"))
    source += rows(target, graph=blocker_graph,
                   **{seeds_item.SEEDS + "ontology/status": "in_progress"})
    return source


@pytest.mark.parametrize("item_graph,blocker_graph",
                         [(GRAPH, GRAPH), (EPHEMERAL, EPHEMERAL),
                          (GRAPH, EPHEMERAL), (EPHEMERAL, GRAPH)])
@pytest.mark.parametrize("edge", [seeds_item.BLOCKS, OLD_NS + "blockedOn"])
def test_in_progress_dotted_blocker_is_open_in_every_graph(monkeypatch, edge,
                                                            item_graph, blocker_graph):
    _aliased(monkeypatch, (OLD_NS,))
    value, calls = tracker(monkeypatch, _dotted_blocker(edge, item_graph, blocker_graph))
    item = seeds_item.read_item(value, "test-one", display=True)
    assert item.open_blockers == ("test-epic.20",)
    assert item.unreadable_deps == 0
    assert "<" + OLD_NS + "blockedOn>" in calls[0]


@pytest.mark.parametrize("graph", [GRAPH, EPHEMERAL])
def test_an_unconfigured_earlier_spelling_is_not_read(monkeypatch, graph):
    # The earlier namespace is read only when [operator] vocabulary_aliases
    # lists it. Without the alias the edge is not even queried, which is why
    # `st ops doctor` names any stored spelling that nothing reads.
    _aliased(monkeypatch, ())
    value, calls = tracker(monkeypatch, rows(graph=graph))
    assert seeds_item.read_item(value, "test-one", display=True).open_blockers == ()
    assert OLD_NS + "blockedOn" not in calls[0]


def test_ask_metadata_is_preserved_by_exact_projection(monkeypatch):
    source = rows(**{
        seeds_item.SEEDS + "ontology/issueType": "ask",
        seeds_item.SEEDS + "ontology/askDefault": "Keep the existing choice",
    })
    source += [
        {"graph": GRAPH, "s": SUBJECT, "p": seeds_item.SEEDS + "ontology/unblocks", "o": seeds_item.SEEDS + "item/test-linked", "kind": "iri"},
        {"graph": GRAPH, "s": SUBJECT, "p": seeds_item.SEEDS + "ontology/expiresAt", "o": "2026-12-01T00:00:00Z", "kind": seeds_item.XSD + "dateTime"},
    ]
    value, _ = tracker(monkeypatch, source)
    item = seeds_item.read_item(value, "test-one")
    assert (item.issue_type, item.unblocks, item.default, item.expires_at) == (
        "ask", "test-linked", "Keep the existing choice", "2026-12-01T00:00:00Z")


@pytest.mark.parametrize("graph", [GRAPH, GRAPH + "#seeds-ephemeral"])
def test_display_detects_legacy_elsewhere_on_board_in_one_query(monkeypatch, graph):
    from rdflib import Dataset, Literal, URIRef

    store = Dataset()
    legacy = URIRef(seeds_item.LEGACY)
    for number in range(3):
        store.graph(URIRef(graph)).add((URIRef(f"urn:other:{number}"), legacy, Literal(1)))
    value, _ = tracker(monkeypatch, [])
    value._native_projection = None
    expected = SimpleNamespace(id="test-one")
    monkeypatch.setattr(value, "get", lambda key: expected)
    calls = []

    def query(proof, text, timeout, *, verbose):
        calls.append(text)
        result = [{str(k): str(v) for k, v in row.asdict().items()}
                  for row in store.query(text)]
        assert len(result) == 1
        return {"rows": result}

    monkeypatch.setattr(seeds_item, "_query", query)
    assert seeds_item.read_item(value, "test-one", display=True) is expected
    assert len(calls) == 1


@pytest.mark.parametrize("status", ["in_review", "awaiting_acceptance"])
def test_review_wait_status_preserved(monkeypatch, status):
    value, _ = tracker(monkeypatch, rows(**{seeds_item.SEEDS + "ontology/status": status}))
    assert seeds_item.read_item(value, "test-one").status == status


@pytest.mark.parametrize("status", ["in_progress", "open", "closed", "tombstone"])
def test_show_uses_selected_board_blocker_vocabulary(tmp_path, monkeypatch, status):
    from rdflib import Dataset, Literal, URIRef
    from shantytown import config, operator_policy
    from shantytown.notify import _stall_blocked

    def policy(root=None):
        return config.OperatorPolicy(vocabulary_aliases=(OLD_NS,) if root == tmp_path else ())

    monkeypatch.setattr(operator_policy, "current", policy)
    edge = OLD_NS + "blockedOn"
    target = seeds_item.SEEDS + "item/test-two"
    store = Dataset()
    graph = store.graph(URIRef(GRAPH))
    graph.add((URIRef(SUBJECT), URIRef(edge), URIRef(target)))
    for row in rows() + rows(target, **{seeds_item.SEEDS + "ontology/status": status,
                                        seeds_item.SCHEMA + "keywords": "parked:by-design"}):
        obj = (URIRef(row["o"]) if row["kind"] == "iri"
               else Literal(row["o"], datatype=URIRef(row["kind"])))
        graph.add((URIRef(row["s"]), URIRef(row["p"]), obj))
    value, calls = tracker(monkeypatch, [])

    def query(proof, text, timeout, *, verbose):
        calls.append(text)
        return {"rows": [{str(k): str(v) for k, v in row.asdict().items()}
                         for row in store.query(text)]}

    monkeypatch.setattr(seeds_item, "_query", query)
    item = work_item.command(Namespace(root=tmp_path, item="test-one", item_action="show"), value)
    assert item["open_blockers"] == (() if status in ("closed", "tombstone") else ("test-two",))
    assert _stall_blocked(item) is (status not in ("closed", "tombstone"))
    assert len(calls) == 1 and f"<{edge}>" in calls[0]


def _blocked_by(monkeypatch, state):
    """One item held by test-blocker, behind both the item read and the plate read.

    The plate reads run as real SPARQL: canned rows could not show that the two
    readers judge the same stored blocker differently."""
    from rdflib import Dataset, Literal, URIRef
    from shantytown import seeds_plate

    target = seeds_item.SEEDS + "item/test-blocker"
    source = rows(**{seeds_item.BLOCKS: target})
    if state is not None:
        source += rows(target, **{seeds_item.SEEDS + "ontology/status": state})
    store = Dataset()
    graph = store.graph(URIRef(GRAPH))
    for row in source:
        value = (URIRef(row["o"]) if row["kind"] == "iri"
                 else Literal(row["o"]) if row["kind"].endswith("string")
                 else Literal(row["o"], datatype=URIRef(row["kind"])))
        graph.add((URIRef(row["s"]), URIRef(row["p"]), value))
    value, _ = tracker(monkeypatch, source)

    def query(proof, text, timeout):
        return {"rows": [{str(k): v.toPython() for k, v in row.asdict().items()}
                         for row in store.query(text)]}

    monkeypatch.setattr(seeds_plate, "_query", query)
    return value


@pytest.mark.parametrize("state,held", [("open", True), ("closed", False), ("tombstone", False)])
def test_item_read_and_plate_agree_on_a_blocker_with_a_read_status(monkeypatch, state, held):
    # A deleted blocker left the item ready on the plate, and the start was then
    # refused because the item read still counted it as open.
    from shantytown import seeds_plate

    value = _blocked_by(monkeypatch, state)
    item = seeds_item.read_item(value, "test-one")
    assert item.open_blockers == (("test-blocker",) if held else ())
    assert item.unreadable_deps == 0
    ready = seeds_plate.unblocked_ids(value._proof, [{"id": "test-one", "status": "open"}])
    assert ready == (set() if held else {"test-one"})
    # An open blocker is ready work itself, so exactly one item counts each time.
    assert seeds_plate.ready_count(value._proof) == 1


def test_a_missing_blocker_still_holds_the_item_read(monkeypatch):
    # No status is no proof of a deletion. The plate is looser here on purpose
    # (see unblocked_ids); the strict item read decides whether work may start.
    from shantytown import seeds_plate

    value = _blocked_by(monkeypatch, None)
    assert seeds_item.read_item(value, "test-one").open_blockers == ("test-blocker",)
    assert seeds_plate.unblocked_ids(
        value._proof, [{"id": "test-one", "status": "open"}]) == {"test-one"}


def test_a_failed_read_refuses_even_when_the_blocker_was_deleted(monkeypatch):
    from shantytown import seeds_plate

    value = _blocked_by(monkeypatch, "tombstone")

    def failed(*args, **kwargs):
        raise TimeoutError("store did not answer")

    monkeypatch.setattr(seeds_item, "_query", failed)
    monkeypatch.setattr(seeds_plate, "_query", failed)
    with pytest.raises(TimeoutError):
        seeds_item.read_item(value, "test-one")
    with pytest.raises(TimeoutError):
        seeds_plate.unblocked_ids(value._proof, [{"id": "test-one", "status": "open"}])


def test_a_blocker_read_as_both_deleted_and_open_refuses(monkeypatch):
    target = seeds_item.SEEDS + "item/test-blocker"
    status = seeds_item.SEEDS + "ontology/status"
    source = rows(**{seeds_item.BLOCKS: target}) + rows(target, **{status: "tombstone"})
    source.append({"graph": GRAPH, "s": target, "p": status, "o": "open",
                   "kind": seeds_item.XSD + "string"})
    value, _ = tracker(monkeypatch, source)
    with pytest.raises(ValueError):
        seeds_item.read_item(value, "test-one")


@pytest.mark.parametrize("dep,blocks,stalled", [
    ({"status": "open"}, True, True),
    ({"status": "closed"}, False, False),
    ({"status": "tombstone", "title": "deleted item"}, False, False),
    ({}, True, None),
    ({"status": None}, True, None),
    ({"status": ""}, True, None),
    ({"status": "Tombstone"}, True, None),
    ({"status": "deleted"}, True, None),
    ({"status": "tombstone", "title": "[missing issue: test-blocker]"}, False, None),
])
def test_only_an_exact_deleted_status_releases_a_blocker(dep, blocks, stalled):
    from shantytown.beads import is_open_blocker
    from shantytown.notify import _stall_blocked

    edge = {"id": "test-blocker", "dependency_type": "blocks", **dep}
    assert is_open_blocker(edge) is blocks
    assert _stall_blocked({"dependencies": [edge]}) is stalled
