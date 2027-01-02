"""Wire projection preserves plate semantics without hydrating issue bodies."""

import json

import pytest
from shantytown import br, seeds_plate
from shantytown.sd import SdTracker, StoreProof
from sparql_once import ask

G = "https://example.test/project/test"
PROOF = StoreProof("--quipu", None, "https://example.test", "test", G)


_REAL_SCHEMA_CHECK = seeds_plate.uses_native_schema


@pytest.fixture(autouse=True)
def native_schema(monkeypatch):
    monkeypatch.setattr(seeds_plate, "uses_native_schema", lambda *a, **kw: True)
    monkeypatch.setattr(seeds_plate, "owner_shape_supported", lambda *a, **kw: True)


def fields(id="test-held", **overrides):
    row = {
        "id": id,
        "title": "actual work",
        "status": "in_progress",
        "assignee": "worker",
        "priority": 1,
        "issue_type": "task",
    }
    row.update(overrides)
    inverse = {v: k for k, v in seeds_plate.FIELDS.items()}
    return [
        {
            "subject": seeds_plate.SEEDS + "item/" + id,
            "graph": G,
            "predicate": inverse[k],
            "value": v,
        }
        for k, v in row.items()
    ]


def answer(wire):
    return {"rows": wire, "count": len(wire), "truncated": False}


def change_answer(request, store, tx, records=()):
    from urllib.parse import parse_qs, urlsplit
    params = parse_qs(urlsplit(request.full_url).query)
    since = int(params["since"][0])
    records = [r for r in records if r["tx"] > since and r["graph"] == params["graph"][0]]
    return dict(records=records, since=since,
                next_tx=max((r["tx"] for r in records), default=since),
                watermark_tx=tx, capture="new_values",
                source=dict(store_id=store, log_epoch="epoch"))


def reader(monkeypatch, wire):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(
        seeds_plate, "_query", lambda proof, query, timeout: answer(wire)
    )
    monkeypatch.setattr(
        tracker,
        "_bd",
        lambda *args: (_ for _ in ()).throw(AssertionError("hydration escaped")),
    )
    return br.plate_reader(tracker, require_complete=True)


def test_held_positive_and_empty_control(monkeypatch):
    assert reader(monkeypatch, fields())("worker").id == "test-held"
    assert reader(monkeypatch, [])("worker") is None


def test_owner_scope_and_lean_fields_on_actual_request(monkeypatch):
    # Wire-only fixture: every projection read observes one stable store.
    monkeypatch.setattr(seeds_plate.seeds_read_cache, "_watermark",
                        lambda *args: ("wire-fixture", 1))
    observed = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return json.dumps(answer(fields())).encode()

    def send(request, timeout):
        if request.get_method() == "GET":
            response = Response()
            response.read = lambda size: json.dumps(change_answer(request, "wire-fixture", 1)).encode()
            return response
        observed.append(json.loads(request.data)["query"])
        assert request.full_url == PROOF.quipu_url + "/query"
        return Response()

    monkeypatch.setattr(seeds_plate, "urlopen", send)
    assert seeds_plate.owner_rows(PROOF, "rig/worker").exact()[0]["id"] == "test-held"
    query = observed[0]
    assert "rig%2Fworker" in query and '"worker"' in query
    assert G + "#seeds-ephemeral" in query
    assert (
        "description" not in query and "notes" not in query and "retained" not in query
    )
    # aegis-ygz F1: one candidate arm and one guard arm per graph. The old
    # per-spelling, per-status arms (24 for one owner) cost the managed reader
    # one pass each and put the plate past its 999ms deadline.
    assert query.count(" UNION ") == 3, query
    assert query.count("VALUES ?o ") == 4 and query.count("VALUES ?st ") == 2


@pytest.mark.parametrize(
    "change",
    [
        {"title": None},
        {"status": "weird"},
        {"priority": True},
        {"priority": 5},
        {"assignee": "other"},
    ],
)
def test_invalid_candidate_is_unknown_never_empty(monkeypatch, change):
    with pytest.raises(RuntimeError, match="plate"):
        reader(monkeypatch, fields(**change))("worker")


def test_failure_has_no_hydration_fallback(monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(
        seeds_plate, "_query", lambda *a: (_ for _ in ()).throw(OSError("offline"))
    )
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("fallback hydration"))
    with pytest.raises(RuntimeError, match="offline"):
        br.plate_reader(tracker, require_complete=True)("worker")


def test_held_rank_messages_and_deferral_excluded(monkeypatch):
    wire = fields("test-message", title="inbox: not work", status="hooked")
    wire += fields("test-deferred", status="deferred")
    wire += fields("test-open", status="open", priority=0)
    wire += fields()
    assert reader(monkeypatch, wire)("worker").id == "test-held"


def test_ambiguous_ephemeral_shadow_is_unknown(monkeypatch):
    wire = fields()
    wire += [dict(wire[0], graph=G + "#seeds-ephemeral")]
    with pytest.raises(RuntimeError, match="shared and ephemeral"):
        reader(monkeypatch, wire)("worker")


def test_date_and_label_values_are_preserved(monkeypatch):
    wire = fields(
        defer_until={"datatype": "xsd:dateTime", "value": "2099-01-01T00:00:00Z"},
        labels="desk",
    )
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer(wire))
    row = seeds_plate.owner_rows(PROOF, "worker").exact()[0]
    assert row["labels"] == ["desk"] and row["defer_until"].startswith("2099")


@pytest.mark.parametrize(
    "payload",
    [
        {"rows": [], "count": 1, "truncated": False},
        {"rows": [], "count": 0, "truncated": True},
        {"rows": [], "count": 0},
    ],
)
def test_incomplete_wire_is_unknown(monkeypatch, payload):
    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def read(self, size):
            return json.dumps(payload).encode()

    monkeypatch.setattr(seeds_plate, "urlopen", lambda *a, **k: Response())
    assert not seeds_plate.owner_rows(PROOF, "worker").complete


def test_projected_readiness_drives_open_rank_and_preserves_unknown(monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    wire = fields("test-a", status="open") + fields("test-z", status="open")

    def query(proof, query, timeout):
        if "AS ?subject" in query:
            return answer(wire)
        assert "blockedOn" in query and "related" not in query
        return answer([{"id": "test-z", "graph": G, "evidence": "eligible"}])

    monkeypatch.setattr(seeds_plate, "_query", query)
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("CLI hydration"))
    assert br.plate_reader(tracker, require_complete=True)("worker").id == "test-z"
    monkeypatch.setattr(
        seeds_plate, "_query", lambda *a: (_ for _ in ()).throw(OSError("offline"))
    )
    assert not tracker.plate_ready_ids("worker").complete


def test_aggregate_counts_have_no_payload_read_and_validate_negative(monkeypatch):
    queries = []

    def query(proof, query, timeout):
        queries.append(query)
        assert "COUNT(DISTINCT ?s)" in query and "description" not in query
        return answer([{"n": 2 if "?priority <= 1" in query else 5}])

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.unassigned_counts(PROOF) == (5, 2)
    assert len(queries) == 2
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer([{"n": False}]))
    with pytest.raises(ValueError):
        seeds_plate.unassigned_counts(PROOF)


@pytest.mark.parametrize("revision", [True, False])
def test_format_probe_distinguishes_legacy_without_false_empty(monkeypatch, revision):
    queries = []
    monkeypatch.setattr(
        seeds_plate,
        "_query",
        lambda proof, q, t: queries.append(q) or {"result": revision},
    )
    assert _REAL_SCHEMA_CHECK(PROOF) is (not revision)
    assert len(queries) == 1
    assert G in queries[0] and G + "#seeds-ephemeral" in queries[0]


def test_schema_read_failure_has_no_fallback(monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(
        seeds_plate,
        "uses_native_schema",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("format offline")),
    )
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("hydration fallback"))
    with pytest.raises(RuntimeError, match="format offline"):
        br.plate_reader(tracker, require_complete=True)("worker")


def test_disappeared_candidate_is_unknown(monkeypatch):
    calls = []

    def query(proof, query, timeout):
        calls.append(query)
        return (
            answer([{"subject": seeds_plate.SEEDS + "item/test-held", "graph": G}])
            if len(calls) == 1
            else answer([])
        )

    monkeypatch.setattr(seeds_plate, "_query", query)
    result = seeds_plate.owner_rows(PROOF, "worker")
    assert not result.complete and "disappeared" in result.caveat


def test_field_from_other_graph_is_unknown(monkeypatch):
    calls = []

    def query(proof, query, timeout):
        calls.append(query)
        if len(calls) == 1:
            return answer(
                [{"subject": seeds_plate.SEEDS + "item/test-held", "graph": G}]
            )
        return answer([dict(row, graph=G + "#seeds-ephemeral") for row in fields()])

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert not seeds_plate.owner_rows(PROOF, "worker").complete


def test_external_gate_readiness_and_lapse_in_actual_rdf(monkeypatch, tmp_path, capsys):
    from shantytown import haul_snapshot
    # This fixture changes gate RDF without changing the active item. Keep the
    # field snapshot certified while proving readiness is re-read on a hit.
    monkeypatch.setattr(haul_snapshot.cache, '_watermark_once', lambda *a: ('fixture', 1))
    from rdflib import Dataset, URIRef, Literal, RDF
    from shantytown import feed_check, stop_event, stop_policy
    from shantytown.answer import Answer
    from shantytown.protocols import Agent
    from types import SimpleNamespace

    data = Dataset()
    graph = data.graph(URIRef(G))
    rows = []
    for name, state in (("future", "2030-01-01T00:00:00Z"),
                        ("lapsed", "2020-01-01T00:00:00Z"),
                        ("bad", "not-json"), ("free", None)):
        subject = URIRef(seeds_plate.SEEDS + "item/" + name)
        graph.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + "Action")))
        graph.add((subject, URIRef(seeds_plate.SCHEMA + "identifier"), Literal(name)))
        graph.add((subject, URIRef(seeds_plate.SEEDS + "ontology/status"), Literal("in_progress")))
        rows.append({"id": name, "status": "in_progress", "assignee": "worker",
                     "priority": 1, "created_at": "2026-01-01T00:00:00Z"})
        if state is not None:
            ledger = state if name == "bad" else json.dumps({
                "version": 1, "blockers": {}, "managed_status": False,
                "generation": 0, "events": [], "gates": [{
                    "who": "owner", "reason": "install custody", "recheck_at": state,
                    "actor": "lead", "created_at": "2026-01-01T00:00:00Z"}]})
            graph.add((subject, URIRef(seeds_plate.SEEDS + "ontology/externalBlockerState"), Literal(ledger)))

    def query(proof, query, timeout):
        return answer([{str(k): value.toPython() for k, value in row.asdict().items()}
                       for row in ask(data, query)])

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.unblocked_ids(PROOF, rows) == {"free", "lapsed"}

    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "_use_remote_projection", lambda: True)
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    selected = [rows[0]]
    monkeypatch.setattr(seeds_plate, "owner_rows", lambda *a, **kw:
                        Answer.complete_read(selected, how="isolated owner fixture"))
    monkeypatch.setattr(feed_check, "_br_tracker", lambda *a: tracker)
    monkeypatch.setattr(feed_check, "bd_cwd", lambda *a: None)
    monkeypatch.setattr(feed_check, "haul_hold_reason", lambda *a: "")
    monkeypatch.setattr(stop_policy, "stop_advice", lambda *a: None)
    monkeypatch.setattr(stop_event, "_bd_json", lambda *a, **kw: [])
    monkeypatch.setattr(stop_event, "_ceiling_took_the_stop", lambda *a: (False, None, None))
    card = Agent(name="worker", role="worker", pane="p", harness="codex")
    registry = SimpleNamespace(get=lambda name: card)
    stop_event._haul(registry, None, "worker", tmp_path)
    assert capsys.readouterr().out == "", "future-gated active work must not re-prompt"
    # Only the persisted gate instant changes. Native projection and real stop
    # hook must restore the same active anchor when that gate has lapsed.
    subject = URIRef(seeds_plate.SEEDS + "item/future")
    predicate = URIRef(seeds_plate.SEEDS + "ontology/externalBlockerState")
    old = str(next(graph.objects(subject, predicate)))
    graph.set((subject, predicate, Literal(old.replace("2030-01-01", "2020-01-01"))))
    stop_event._haul(registry, None, "worker", tmp_path)
    output = capsys.readouterr().out
    assert "HAUL RESUME" in output and "future" in output


@pytest.mark.parametrize("value", ["not-json", "[]", '{"version":2,"blockers":{}}',
    '{"version":1,"blockers":{},"gates":[{"who":"owner","reason":"wait","recheck_at":"junk"}]}',
    '{"version":1,"blockers":{"x":{"state":"unknown"}}}',
    "x" * 65_537])
def test_unreadable_external_state_never_proves_readiness(monkeypatch, value):
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer([
        {"id": "test-a", "graph": G, "evidence": "eligible", "externalState": value}]))
    assert seeds_plate.unblocked_ids(PROOF, [{"id": "test-a", "status": "in_progress"}]) == set()


def test_ambiguous_or_orphaned_external_state_stays_held(monkeypatch):
    valid = {"version": 1, "blockers": {}, "managed_status": False,
             "generation": 0, "events": []}
    wire = [{"id": "test-a", "graph": G, "evidence": "eligible",
             "externalState": json.dumps(valid)},
            {"id": "test-a", "graph": G, "evidence": "eligible",
             "externalState": json.dumps(dict(valid, generation=1))},
            {"id": "test-b", "graph": G, "evidence": "eligible",
             "externalEdge": "https://example.test/external"}]
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer(wire))
    assert seeds_plate.unblocked_ids(PROOF, [
        {"id": "test-a", "status": "in_progress"},
        {"id": "test-b", "status": "in_progress"}]) == set()


def test_readiness_response_cannot_escape_its_batch(monkeypatch):
    rows = [{"id": f"test-{i}", "status": "open"} for i in range(251)]
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer([{"id": "test-250"}]))
    with pytest.raises(ValueError, match="readiness"):
        seeds_plate.unblocked_ids(PROOF, rows)


def test_readiness_keeps_blocker_evidence_graph_local(monkeypatch):
    ephemeral = G + "#seeds-ephemeral"
    wire = [
        {"id": "test-free", "graph": G, "evidence": "eligible"},
        {"id": "test-held", "graph": G, "evidence": "eligible"},
        {"id": "test-held", "graph": G, "evidence": "blocked"},
        {"id": "test-shadow", "graph": G, "evidence": "eligible"},
        {"id": "test-shadow", "graph": ephemeral, "evidence": "eligible"},
        {"id": "test-shadow", "graph": ephemeral, "evidence": "blocked"},
    ]
    calls = []

    def query(proof, query, timeout):
        calls.append(query)
        return answer(wire)

    monkeypatch.setattr(seeds_plate, "_query", query)
    rows = [{"id": ident, "status": "open"}
            for ident in ("test-free", "test-held", "test-shadow")]
    assert seeds_plate.unblocked_ids(PROOF, rows) == {"test-free", "test-shadow"}
    assert len(calls) == 1, "eligibility and blockers must share one observation"


@pytest.mark.parametrize("blocked_on", seeds_plate.BLOCKED_ON)
def test_readiness_native_semantics_in_actual_rdf(monkeypatch, blocked_on):
    from rdflib import Dataset, URIRef, Literal, RDF

    data = Dataset()
    native = URIRef(blocked_on)
    status = URIRef(seeds_plate.SEEDS + "ontology/status")
    identifier = URIRef(seeds_plate.SCHEMA + "identifier")
    action = URIRef(seeds_plate.SCHEMA + "Action")
    rows = []

    def item(name, graph=G, state="open", expected_state="open"):
        subject = URIRef(seeds_plate.SEEDS + "item/" + name)
        target = data.graph(URIRef(graph))
        target.add((subject, RDF.type, action))
        target.add((subject, identifier, Literal(name)))
        target.add((subject, status, Literal(state)))
        if not any(row["id"] == name for row in rows):
            rows.append({"id": name, "status": expected_state})
        return subject, target

    for name, state in (("free", None), ("closed", "closed"),
                        ("tombstone", "tombstone"), ("active", "open"),
                        ("missing", None), ("unknown", "unrecognized")):
        subject, target = item(name)
        if name != "free":
            blocker = URIRef("https://example.test/blocker/" + name)
            target.add((subject, native, blocker))
            if state is not None:
                target.add((blocker, status, Literal(state)))
    subject, target = item("related")
    blocker = URIRef("https://example.test/blocker/related")
    target.add((subject, URIRef(seeds_plate.SEEDS + "ontology/related"), blocker))
    target.add((blocker, status, Literal("open")))
    subject, target = item("foreign-status")
    blocker = URIRef("https://example.test/blocker/foreign")
    target.add((subject, native, blocker))
    data.graph(URIRef(G + "#seeds-ephemeral")).add((blocker, status, Literal("open")))
    item("changed-status", state="blocked")
    item("ephemeral", graph=G + "#seeds-ephemeral")
    subject, target = item("shadow")
    blocker = URIRef("https://example.test/blocker/shadow")
    target.add((subject, native, blocker))
    target.add((blocker, status, Literal("open")))
    item("shadow", graph=G + "#seeds-ephemeral")

    def query(proof, query, timeout):
        result = ask(data, query)
        return answer([{str(k): value.toPython() for k, value in row.asdict().items()}
                       for row in result])

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.unblocked_ids(PROOF, rows) == {
        "free", "closed", "tombstone", "missing", "related",
        "foreign-status", "ephemeral", "shadow"}


@pytest.mark.parametrize("bad", [
    {"id": "test-a", "graph": "https://example.test/foreign", "evidence": "eligible"},
    {"id": "test-a", "graph": G, "evidence": "unknown"},
    {"id": "test-a", "graph": G},
    {"id": "test-a", "graph": G, "evidence": "blocked"},
])
def test_incomplete_or_foreign_readiness_evidence_is_unknown(monkeypatch, bad):
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer([bad]))
    with pytest.raises(ValueError, match="readiness"):
        seeds_plate.unblocked_ids(PROOF, [{"id": "test-a", "status": "open"}])


def test_readiness_preserves_wire_and_values_budgets(monkeypatch):
    queries = []

    def query(proof, query, timeout):
        queries.append(query)
        # The old batch bound allowed 250 subjects in each of two graphs.
        assert query.count("<https://seeds.local/item/") <= 500
        assert query.endswith("LIMIT 1000")
        return answer([])

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.unblocked_ids(PROOF, [
        {"id": f"test-{i}", "status": "open"} for i in range(251)]) == set()
    assert len(queries) == 3
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer([
        {"id": "test-a", "graph": G, "evidence": "eligible"}] * 1000))
    with pytest.raises(ValueError, match="readiness"):
        seeds_plate.unblocked_ids(PROOF, [{"id": "test-a", "status": "open"}])


@pytest.mark.parametrize("agent_class", [None, "eph-review"])
def test_attribution_uses_declared_headers_and_no_bearer(monkeypatch, agent_class):
    if agent_class:
        monkeypatch.setenv("QUIPU_AGENT_CLASS", agent_class)
    # Wire-only fixture: every projection read observes one stable store.
    monkeypatch.setattr(seeds_plate.seeds_read_cache, "_watermark",
                        lambda *args: ("wire-fixture", 1))
    # This positive control declares a harness instead of inheriting the
    # operator shell's context. A stale SHANTY_AGENT alone stays UNKNOWN.
    for key in ("QUIPU_AGENT", "QUIPU_SESSION", "SEEDS_AGENT_NAME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CODEX_HOME", "fixture-harness")
    monkeypatch.setenv("SHANTY_AGENT", "worker")
    monkeypatch.setenv("SEEDS_SESSION", "test-session")

    def send(request, timeout):
        assert request.get_header("X-quipu-agent") == "worker"
        assert request.get_header("X-quipu-agent-class") == agent_class
        assert request.get_header("X-quipu-session") == "test-session"
        assert request.get_header("Authorization") is None

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def read(self, size):
                value = (change_answer(request, "wire-fixture", 1)
                         if request.get_method() == "GET" else answer([]))
                return json.dumps(value).encode()

        return Response()

    monkeypatch.setattr(seeds_plate, "urlopen", send)
    assert seeds_plate.owner_rows(PROOF, "worker").exact() == []


def test_feed_projection_scopes_idle_owners_and_unassigned(monkeypatch):
    seen = []
    wire = fields("test-owned", assignee="worker", status="in_progress")
    wire += fields("test-unassigned", assignee="", status="open")

    def query(proof, text, timeout):
        seen.append(text)
        return answer(wire)

    monkeypatch.setattr(seeds_plate, "_query", query)
    rows = seeds_plate.owner_rows(PROOF, None, feed_owners=("rig/worker",)).exact()
    assert {row["id"] for row in rows} == {"test-owned", "test-unassigned"}
    discovery = seen[0]
    assert "(^|/|%2F)(worker)$" in discovery
    assert 'FILTER(STR(?owner) != "")' in discovery
    assert G + "#seeds-ephemeral" in discovery
    assert "description" not in discovery


@pytest.mark.parametrize("fault", ["foreign", "disappeared", "offline"])
def test_feed_incomplete_read_never_hydrates_or_claims_empty(monkeypatch, fault):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK hydration"))
    calls = []

    def query(proof, text, timeout):
        calls.append(text)
        if fault == "offline":
            raise OSError("unavailable")
        if fault == "disappeared" and len(calls) > 1:
            return answer([])
        return answer(fields(assignee="other" if fault == "foreign" else "worker"))

    monkeypatch.setattr(seeds_plate, "_query", query)
    from shantytown.answer import PartialAnswer
    with pytest.raises(PartialAnswer):
        tracker.feed_rows(["worker"])


@pytest.mark.parametrize("owner", ["worker", "rig/crew/worker",
                                    seeds_plate.SEEDS + "principal/rig%2Fcrew%2Fworker"])
def test_feed_haul_preserves_short_and_crew_path_owners(monkeypatch, owner):
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer(fields(assignee=owner)))
    row = seeds_plate.owner_rows(PROOF, None, feed_owners=("worker",)).exact()[0]
    assert row["assignee"].split("/")[-1] == "worker"


def test_capacity_projects_blocked_and_open_alongside_held_without_hydration(monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix='test')
    monkeypatch.setattr(tracker, 'prove_store', lambda: PROOF)
    queries = []
    wire = fields('test-held') + fields('test-open', status='open') + fields('test-blocked', status='blocked')
    def query(proof, text, timeout):
        queries.append(text)
        if 'AS ?subject' in text and '?predicate' not in text:
            return answer([{'subject': seeds_plate.SEEDS + 'item/' + name, 'graph': G}
                           for name in ('test-held', 'test-open', 'test-blocked')])
        return answer(wire)
    monkeypatch.setattr(seeds_plate, '_query', query)
    monkeypatch.setattr(tracker, '_bd', lambda *a: pytest.fail('SDK hydration escaped'))
    rows = tracker.capacity_rows('worker').exact()
    assert {row['status'] for row in rows} == {'in_progress', 'open', 'blocked'}
    assert '"blocked"' in queries[0] and '"open"' in queries[0]
    assert 'schema.org/agent' in queries[0] and '"worker"' in queries[0]
    assert not any('description' in text or 'Comment' in text for text in queries)


def test_roster_batch_preserves_hooked_held_and_empty_without_per_owner_reads(monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    wire = fields("test-a", assignee="a", status="hooked")
    wire += fields("test-b", assignee="rig/b", status="in_progress")
    queries = []
    monkeypatch.setattr(seeds_plate, "_query", lambda p, q, t: queries.append(q) or answer(
        [] if q.startswith('SELECT DISTINCT ?id WHERE') else wire))
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK hydration"))
    read = br.plate_reader(tracker, require_complete=True, owners=["a", "rig/b", "empty"])
    assert read("a").id == "test-a"
    assert read("rig/b").id == "test-b"
    assert read("empty") is None
    assert len(queries) == 3  # one roster-wide dependency read, not one per owner
    assert '"hooked"' in queries[0]
    assert "VALUES ?s" in queries[1]
    assert "GRAPH ?g" not in queries[1]
    # A standalone admission reader must not reuse a prior roster positive.
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: (_ for _ in ()).throw(OSError("503")))
    assert not tracker.capacity_rows("a").complete
    # Fresh render replaces the reader-local observation.
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer([]))
    fresh = br.plate_reader(tracker, require_complete=True, owners=["a"])
    assert fresh("a") is None
    assert tracker.capacity_rows("a").exact() == []


def test_roster_outage_is_unknown_for_every_named_owner_without_fallback(monkeypatch):
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    tracker.render_shape_reads = seeds_plate.RenderShapeReads()
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: (_ for _ in ()).throw(OSError("503")))
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK hydration"))
    read = br.plate_reader(tracker, require_complete=True, owners=["a", "b"])
    for owner in ["a", "b"]:
        with pytest.raises(RuntimeError, match="503"):
            read(owner)
    # A failed render cannot return empty capacity or start per-owner retries.
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: pytest.fail("read after refused render"))
    from shantytown.answer import PartialAnswer
    for owner in ("a", "b"):
        with pytest.raises(PartialAnswer, match="503"):
            tracker.capacity_rows(owner).exact()


def test_roster_scope_cannot_include_unassigned_work(monkeypatch):
    seen = []
    monkeypatch.setattr(seeds_plate, "_query", lambda p, q, t: seen.append(q) or answer(fields("test-a", assignee="a")))
    assert seeds_plate.owner_rows(PROOF, None, plate_owners=("a",)).exact()[0]["id"] == "test-a"
    assert 'FILTER(STR(?owner) != "")' not in seen[0]


def test_global_queue_projection_failure_does_not_hydrate(monkeypatch, tmp_path):
    from shantytown import feed_check
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: (_ for _ in ()).throw(OSError("503")))
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK fallback"))
    from shantytown.answer import PartialAnswer
    with pytest.raises(PartialAnswer, match="503"):
        feed_check.queue_state(tmp_path, None, tracker)


@pytest.mark.parametrize("owner", ["", "foreign"])
def test_roster_response_cannot_escape_named_owner_scope(monkeypatch, owner):
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer(fields("test-a", assignee=owner)))
    assert not seeds_plate.owner_rows(PROOF, None, plate_owners=("a",)).complete


@pytest.mark.parametrize("agent, options, expected", [
    ("worker", {"decision": True}, {"open", "blocked", "in_review", "awaiting_acceptance"}),
    (None, {"plate_owners": ("worker",), "capacity": True}, {"open", "blocked", "in_review", "awaiting_acceptance"}),
    (None, {"plate_owners": ("worker",)}, {"open"}),
])
def test_decision_and_roster_capacity_preserve_blocked_scope_in_actual_rdf(
    monkeypatch, agent, options, expected
):
    from rdflib import Dataset, URIRef, Literal, RDF

    data = Dataset()
    graph = data.graph(URIRef(G))
    for status in ("open", "blocked", "in_review", "awaiting_acceptance"):
        subject = URIRef(seeds_plate.SEEDS + "item/test-" + status)
        graph.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + "Action")))
        for predicate, value in (
            (seeds_plate.SCHEMA + "identifier", "test-" + status),
            (seeds_plate.SCHEMA + "name", "scoped work"),
            (seeds_plate.SCHEMA + "agent", "worker"),
            (seeds_plate.SEEDS + "ontology/status", status),
            (seeds_plate.SEEDS + "ontology/priority", 1),
        ):
            graph.add((subject, URIRef(predicate), Literal(value)))
    queries = []

    def query(_proof, text, timeout):
        queries.append(text)
        return answer([
            {str(key): value.toPython() if isinstance(value, Literal) else str(value)
             for key, value in result.asdict().items()}
            for result in ask(data, text)
        ])

    monkeypatch.setattr(seeds_plate, "_query", query)
    try:
        result = seeds_plate.owner_rows(PROOF, agent, **options)
        assert result.complete
        assert {row["status"] for row in result.exact()} == expected
        assert len(queries) == 2
    finally:
        data.close()


def inbox_wide_rows(wire):
    """Wire fixtures for the wide inbox projection and its status rows."""
    from shantytown.seeds_inbox import FIELDS
    grouped, extra = {}, []
    for field in wire:
        if field["predicate"] not in FIELDS:
            continue
        key = (field["subject"], field["graph"])
        row = grouped.setdefault(key, {"subject": key[0], "graph": key[1]})
        name = FIELDS[field["predicate"]]
        if name in row and row[name] != field["value"]:
            extra.append({**row, name: field["value"]})
        else:
            row[name] = field["value"]
    selected = list(grouped.values()) + extra
    return selected + [{"subject": row["subject"], "graph": row["graph"],
                        "kind": "owner-status", "owner_status": row.get("status"),
                        "plain_status": True} for row in selected]


def test_native_inbox_combines_prefixes_and_keeps_closed_receipts(monkeypatch):
    from shantytown.inbox import TrackerInbox
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK hydration"))
    queries = []

    def query(proof, text, timeout):
        queries.append(text)
        if 'LIMIT 3' in text:
            return answer([{'subject': seeds_plate.SEEDS+'item/test-receipt', 'graph': G}])
        if '?predicate ?value' in text:
            from shantytown.seeds_inbox import FIELDS
            return answer([f for f in fields('test-receipt', title='inbox: delivered payload',
                                             status='closed') if f['predicate'] in FIELDS])
        wire = fields("test-modern", title="inbox: marker payload", status="open")
        wire += fields("test-legacy", title="mail: legacy payload", status="blocked")
        if '"deferred", "closed"))' in text or '?predicate ?value' in text and closed[0]:
            wire += fields("test-receipt", title="inbox: delivered payload", status="closed")
        from shantytown.seeds_inbox import FIELDS
        return answer(inbox_wide_rows(wire))

    closed = [False]
    monkeypatch.setattr(seeds_plate, "_query", query)
    box = TrackerInbox(tracker, lambda: pytest.fail("whole board read"),
                       items_for=tracker.inbox_items)
    assert {message.id for message in box.unread("worker")} == {"test-modern", "test-legacy"}
    assert len(queries) == 1  # fresh combined metadata, format and guard observation
    assert "inbox:" in queries[0] and "mail:" in queries[0]
    assert G + "#seeds-ephemeral" in queries[0]
    # The admitted status vocabulary includes closed even for unread reads;
    # only the candidate status filter determines whether receipts are selected.
    assert '"deferred", "closed"))' not in queries[0]
    closed[0] = True
    assert box.find_delivery("worker", "delivered").read
    assert len(queries) == 3
    assert "LIMIT 3" in queries[1]
    assert "?predicate ?value" in queries[2]


@pytest.mark.parametrize("fault", ["offline", "foreign", "ambiguous", "missingfield", "nonmessage"])
def test_native_inbox_uncertainty_does_not_fall_back_to_sdk(monkeypatch, fault):
    from shantytown.answer import PartialAnswer
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK fallback"))
    calls = []

    def query(proof, text, timeout):
        calls.append(text)
        if fault == "offline":
            raise OSError("unavailable")
        wire = fields(title="actual work" if fault == "nonmessage" else "inbox: payload",
                      assignee="other" if fault == "foreign" else "worker")
        if fault == "ambiguous":
            wire += fields(title="inbox: contradictory", status="closed")
        if fault == "missingfield":
            wire = [r for r in wire if r["predicate"] != seeds_plate.SCHEMA + "identifier"]
        from shantytown.seeds_inbox import FIELDS
        return answer(inbox_wide_rows(wire))

    monkeypatch.setattr(seeds_plate, "_query", query)
    with pytest.raises(PartialAnswer):
        tracker.inbox_items("worker").exact()


@pytest.mark.parametrize("include_closed", [False, True])
def test_inbox_query_filters_both_graphs_and_owner_spellings_in_actual_rdf(monkeypatch, include_closed):
    from rdflib import Dataset, URIRef, Literal, RDF
    from shantytown.inbox import TrackerInbox
    data = Dataset()
    cases = [
        ("modern", "inbox: modern", "open", "worker", G),
        ("legacy", "mail: legacy", "blocked", "crew/worker", G + "#seeds-ephemeral"),
        ("receipt", "inbox: delivered payload", "closed", "worker", G),
        ("work", "actual work", "in_progress", "worker", G),
        ("foreign", "inbox: foreign", "open", "other", G),
    ]
    for ident, title, status, owner, graph in cases:
        subject = URIRef(seeds_plate.SEEDS + "item/test-" + ident)
        target = data.graph(URIRef(graph))
        target.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + "Action")))
        for predicate, value in (
            (seeds_plate.SCHEMA + "identifier", "test-" + ident),
            (seeds_plate.SCHEMA + "name", title),
            (seeds_plate.SCHEMA + "agent", owner),
            (seeds_plate.SEEDS + "ontology/status", status),
            (seeds_plate.SEEDS + "ontology/priority", 1),
        ):
            target.add((subject, URIRef(predicate), Literal(value)))
    queries = []

    def query(_proof, text, timeout):
        queries.append(text)
        return answer([{str(k): v.toPython() if isinstance(v, Literal) else str(v)
                        for k, v in row.asdict().items()} for row in ask(data, text)])

    monkeypatch.setattr(seeds_plate, "_query", query)
    try:
        rows = seeds_plate.owner_rows(PROOF, "crew/worker", messages_only=True,
                                      include_closed=include_closed).exact()
        expected = {"test-modern", "test-legacy"} | ({"test-receipt"} if include_closed else set())
        assert {row["id"] for row in rows} == expected
        assert len(queries) == 2
    finally:
        data.close()


@pytest.mark.parametrize("options,statuses", [
    ({}, {"hooked", "in_progress", "open"}),
    ({"decision": True}, {"hooked", "in_progress", "open", "blocked"}),
    ({"capacity": True}, {"hooked", "in_progress", "open", "blocked"}),
    ({"messages_only": True}, {"hooked", "in_progress", "open", "blocked", "deferred"}),
    ({"messages_only": True, "include_closed": True},
     {"hooked", "in_progress", "open", "blocked", "deferred", "closed"}),
])
def test_exact_owner_status_filter_selects_expected_subject_graphs(monkeypatch, options, statuses):
    from collections import Counter
    from rdflib import Dataset, URIRef, Literal, RDF

    data = Dataset()
    expected = []
    graphs = (G, G + "#seeds-ephemeral")
    message = options.get("messages_only", False)
    for graph_name in (*graphs, G + "-foreign"):
        graph = data.graph(URIRef(graph_name))
        for owner in (Literal("worker"), URIRef(seeds_plate.SEEDS + "principal/worker"), Literal("other")):
            for status in ("hooked", "in_progress", "open", "blocked", "deferred", "closed"):
                for title in ("actual work", "inbox: payload", "mail: legacy"):
                    for kind in ("Action", "Thing"):
                        subject = URIRef(seeds_plate.SEEDS + "item/control-" + str(len(graph)))
                        graph.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + kind)))
                        graph.add((subject, URIRef(seeds_plate.SCHEMA + "agent"), owner))
                        graph.add((subject, URIRef(seeds_plate.SEEDS + "ontology/status"), Literal(status)))
                        graph.add((subject, URIRef(seeds_plate.SCHEMA + "name"), Literal(title)))
                        if (graph_name in graphs and str(owner) != "other" and status in statuses
                                and kind == "Action" and title.startswith(("inbox:", "mail:")) == message):
                            expected.append((str(subject), graph_name))
    seen = []

    def query(_proof, text, timeout):
        seen.append(text)
        result = data.query(text)
        assert [str(v) for v in result.vars] == ["subject", "graph", "problem"]
        actual = [(str(row.subject), str(row.graph)) for row in result]
        assert Counter(actual) == Counter(expected)
        # Stop before hydration: this test checks the real candidate query,
        # while existing projection tests cover field reads and uncertainty.
        return answer([])

    monkeypatch.setattr(seeds_plate, "owner_shape_supported", lambda *a, **kw: True)
    monkeypatch.setattr(seeds_plate, "_query", query)
    try:
        assert seeds_plate.owner_rows(PROOF, "worker", **options).exact() == []
        assert len(seen) == 1
        assert 'BIND("unsupported-owner-status" AS ?problem)' in seen[0]
    finally:
        data.close()


def test_feed_type_missing_is_unknown_not_an_actionable_task(monkeypatch):
    wire = [r for r in fields() if r["predicate"] != seeds_plate.SEEDS + "ontology/issueType"]
    monkeypatch.setattr(seeds_plate, "_query", lambda *a: answer(wire))
    from shantytown.answer import PartialAnswer
    with pytest.raises(PartialAnswer):
        seeds_plate.owner_rows(PROOF, None, feed_owners=("worker",)).exact()


def test_unassigned_counts_exclude_decisions_in_both_graphs(monkeypatch):
    from rdflib import Dataset, Literal, Namespace, RDF, URIRef
    data = Dataset()
    schema = Namespace(seeds_plate.SCHEMA)
    seeds = Namespace(seeds_plate.SEEDS)
    for suffix in ("", "#seeds-ephemeral"):
        graph = data.graph(URIRef(G + suffix))
        for name, priority, label, owner in (
            ("ordinary", 1, "ordinary", None),
            ("decision", 0, "decision-needed", None),
            ("owned", 0, "ordinary", "worker"),
            ("low", 3, None, None),
        ):
            node = URIRef(seeds_plate.SEEDS + "item/" + name + suffix)
            graph.add((node, RDF.type, schema.Action))
            graph.add((node, seeds["ontology/status"], Literal("open")))
            graph.add((node, seeds["ontology/priority"], Literal(priority)))
            if label is not None:
                graph.add((node, schema.keywords, Literal(label)))
            if owner is not None:
                graph.add((node, schema.agent, Literal(owner)))
    def query(proof, text, timeout):
        return answer([{"n": int(row[0])} for row in ask(data, text)])
    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.unassigned_counts(PROOF) == (4, 2)


def test_feed_rows_real_graph_keeps_worker_plate_and_unassigned_dream(monkeypatch):
    """Exercise selection, field projection and readiness, not a mocked feed."""
    from rdflib import Dataset, URIRef, Literal, RDF
    data = Dataset()
    for ident, owner, status, graph in [
        ("test-owned", "worker", "in_progress", G),
        ("test-ready", "crew/worker", "open", G),
        ("test-dream", None, "open", G + "#seeds-ephemeral"),
        ("test-other", "other", "open", G),
    ]:
        subject = URIRef(seeds_plate.SEEDS + "item/" + ident)
        target = data.graph(URIRef(graph))
        target.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + "Action")))
        for predicate, value in [
            (seeds_plate.SCHEMA + "identifier", ident),
            (seeds_plate.SCHEMA + "name", "actual work"),
            (seeds_plate.SEEDS + "ontology/status", status),
            (seeds_plate.SEEDS + "ontology/priority", 1),
            (seeds_plate.SEEDS + "ontology/issueType", "task"),
        ]:
            target.add((subject, URIRef(predicate), Literal(value)))
        if owner is not None:
            target.add((subject, URIRef(seeds_plate.SCHEMA + "agent"), Literal(owner)))
    def query(_proof, text, timeout):
        return answer([{str(k): v.toPython() if isinstance(v, Literal) else str(v)
                        for k, v in row.asdict().items()} for row in ask(data, text)])
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("SDK hydration"))
    monkeypatch.setattr(seeds_plate, "_query", query)
    try:
        ready, active = tracker.feed_rows(["worker"])
        assert {row["id"] for row in ready} == {"test-ready", "test-dream"}
        assert {row["id"] for row in active} == {"test-owned"}
    finally:
        data.close()


@pytest.mark.parametrize("motion", ["settles", "never", "cache-unavailable"])
def test_owner_projection_retries_a_moving_snapshot(monkeypatch, tmp_path, motion):
    cache = seeds_plate.seeds_read_cache
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("ST_SEEDS_READ_CACHE", raising=False)
    monkeypatch.setattr(cache, "_WATERMARK_MAX_AGE", 0)
    observed = {"marks": 0, "queries": 0, "tx": 10, "records": []}
    def watermark(*args):
        observed["marks"] += 1
        return ("fixture-store", observed["tx"])
    monkeypatch.setattr(cache, "_watermark", watermark)
    if motion == "cache-unavailable":
        def unavailable():
            raise OSError("fixture cache unavailable")
        monkeypatch.setattr(cache, "_directory", unavailable)
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): return json.dumps(answer(fields())).encode()
    def send(request, timeout):
        if request.get_method() == "GET":
            data = change_answer(request, "fixture-store", observed["tx"], observed["records"])
            response = Response()
            response.read = lambda size: json.dumps(data).encode()
            return response
        observed["queries"] += 1
        if motion == "never" or (motion == "settles" and observed["queries"] == 2):
            observed["tx"] += 1
            observed["records"].append(dict(tx=observed["tx"], graph=G,
                entity=seeds_plate.SEEDS + "item/test-held",
                attribute=seeds_plate.SCHEMA + "name", op="assert"))
        return Response()
    monkeypatch.setattr(seeds_plate, "urlopen", send)
    result = seeds_plate.owner_rows(PROOF, "worker")
    if motion == "never":
        assert not result.complete
        assert observed["queries"] == 6
    else:
        assert result.exact()[0]["id"] == "test-held"
        assert observed["queries"] == (4 if motion == "settles" else 2)


@pytest.mark.parametrize('marker', [
    {'labels': 'deploy-operation'},
    {'agent_context': json.dumps({'deploy_admission': {'phase': 'prepared'}})},
])
def test_operation_marker_survives_native_owner_projection(monkeypatch, marker):
    from shantytown.feed_check import hauls
    from shantytown.stop_event import _assigned_to
    monkeypatch.setattr(seeds_plate, '_query', lambda *a, **k: answer(fields(**marker)))
    row = seeds_plate.owner_rows(PROOF, 'worker').exact()[0]
    assert hauls([row]) == {}
    assert _assigned_to('worker', [row]) == []


def test_large_ready_cohort_projects_all_fields_without_hydration(monkeypatch):
    """A valid 1,100-item queue crosses the old 10k field cap, not item cap."""
    import re
    monkeypatch.setattr(seeds_plate.seeds_read_cache, "certify_projection", lambda *a: None)
    wires = {}
    for i in range(1100):
        ident = f"test-dense-{i}"
        wires[seeds_plate.SEEDS + "item/" + ident] = fields(
            id=ident, status="open", created_at="2026-11-01T00:00:00Z",
            updated_at="2026-11-01T00:00:00Z", lane="next", rank="1",
            spec_version="v1", spec_ack_version="v1", spec_ack_actor="worker")
    counts = []
    def query(proof, text, timeout):
        if "?predicate ?value" not in text:
            return answer([{"subject": s, "graph": G} for s in wires])
        selected = set(re.findall(r"<([^>]+/item/test-dense-\d+)>", text))
        wire = [row for s in selected for row in wires[s]]
        counts.append(len(wire))
        return answer(wire[:10000])
    monkeypatch.setattr(seeds_plate, "_query", query)
    rows = seeds_plate.owner_rows(PROOF, None, feed_owners=("worker",)).exact()
    assert {r["id"] for r in rows} == {f"test-dense-{i}" for i in range(1100)}
    assert sum(counts) > 10000
    assert max(counts) < 10000


def test_owner_field_response_at_limit_remains_unknown(monkeypatch):
    monkeypatch.setattr(seeds_plate.seeds_read_cache, "certify_projection", lambda *a: None)
    def query(proof, text, timeout):
        if "?predicate ?value" not in text:
            return answer([{"subject": seeds_plate.SEEDS + "item/test-held", "graph": G}])
        return answer(fields()[:1] * 10000)
    monkeypatch.setattr(seeds_plate, "_query", query)
    from shantytown.answer import PartialAnswer
    with pytest.raises(PartialAnswer, match="field budget"):
        seeds_plate.owner_rows(PROOF, "worker").exact()


def test_published_blocker_changes_invalidate_owner_membership():
    assert set(seeds_plate.BLOCKED_ON) <= seeds_plate.OWNER_MEMBERSHIP


def test_refill_observation_ignores_unused_large_notes_but_keeps_park_gate(
        tmp_path, monkeypatch):
    from shantytown.refill import Refiller
    from shantytown.answer import PartialAnswer

    tracker = SdTracker(quipu=PROOF.quipu_url, prefix='test')
    monkeypatch.setattr(tracker, 'prove_store', lambda: PROOF)
    monkeypatch.setattr(tracker, '_use_remote_projection', lambda: True)
    monkeypatch.setattr(seeds_plate.seeds_read_cache, 'certify_projection', lambda *a: None)
    wires = {
        seeds_plate.SEEDS + 'item/test-held': fields(created_at='2026-01-01T00:00:00Z'),
        seeds_plate.SEEDS + 'item/test-parked': fields(
            id='test-parked', created_at='2026-01-01T00:00:00Z',
            defer_until='2099-01-01T00:00:00Z'),
    }
    notes = seeds_plate.SEEDS + 'ontology/notes'
    queries = []

    def query(proof, text, timeout):
        queries.append(text)
        if '?predicate ?value' not in text:
            return answer([{'subject': s, 'graph': G} for s in wires])
        wire = [r for rows in wires.values() for r in rows]
        if notes in text:
            wire.append({'subject': next(iter(wires)), 'graph': G,
                         'predicate': notes, 'value': 'x' * 65537})
        return answer(wire)

    monkeypatch.setattr(seeds_plate, '_query', query)
    monkeypatch.setattr(tracker, '_bd', lambda *a: pytest.fail('SDK hydration escaped'))
    # Pending custody work keeps this projection test on the observation path
    # even when no worker is free to accept another dispatch.
    directory = tmp_path / 'refill'
    directory.mkdir()
    (directory / 'state.json').write_text(json.dumps({
        'pending': {'worker': {'item': 'test-held', 'at': 999}},
    }))
    feeder = Refiller(tmp_path, None, None, None,
                      snapshot=lambda: ([], tracker.active_rows(['worker']).exact()),
                      preview=lambda *a: pytest.fail('no free worker'),
                      dispatch=lambda *a: pytest.fail('no dispatch'),
                      free=lambda: [], members=lambda: ['worker'], clock=lambda: 1000)
    feeder.sweep()
    journal = tmp_path / 'refill' / 'observations.jsonl'
    assert journal.exists(), 'unused notes must not stop natural observation collection'
    observation = json.loads(journal.read_text())
    assert observation['split']['occupied_before'] == {'now': 0, 'next': 1, 'later': 0}
    assert not any(notes in q for q in queries)
    # Consumers that need quiet-wait evidence retain the original bounded refusal.
    with pytest.raises(PartialAnswer, match='quiet-wait notes exceed'):
        seeds_plate.owner_rows(PROOF, None, feed_owners=('worker',),
                               active_only=True, include_waits=True).exact()


@pytest.fixture
def external_rdf(monkeypatch):
    from rdflib import Dataset, URIRef, Literal, RDF
    data = Dataset()
    identifier = 'test-external'
    subject = URIRef(seeds_plate.SEEDS + 'item/' + identifier)
    def load(ledger, edges=(), graph=G, literal_edge=False):
        target = data.graph(URIRef(graph))
        target.add((subject, RDF.type, URIRef(seeds_plate.SCHEMA + 'Action')))
        target.add((subject, URIRef(seeds_plate.SCHEMA + 'identifier'), Literal(identifier)))
        target.add((subject, URIRef(seeds_plate.SEEDS + 'ontology/status'), Literal('in_progress')))
        target.add((subject, URIRef(seeds_plate.SEEDS + 'ontology/externalBlockerState'), Literal(json.dumps(ledger))))
        for edge in edges:
            target.add((subject, URIRef(seeds_plate.SEEDS + 'ontology/externalBlockedOn'),
                        Literal(edge) if literal_edge else URIRef(edge)))
    def query(proof, query, timeout):
        return answer([{str(k): v.toPython() for k, v in row.asdict().items()}
                       for row in ask(data, query)])
    monkeypatch.setattr(seeds_plate, '_query', query)
    def ready():
        return seeds_plate.unblocked_ids(PROOF, [{'id': identifier, 'status': 'in_progress'}])
    return load, ready


def external_ledger():
    return dict(version=1, blockers={}, managed_status=False, generation=0, events=[])


def external_blocker(iri):
    return dict(iri=iri, graph=None, ask='ASK {}', condition='ask', state='done',
                observed_at=None, actor='owner', created_at='2026-01-01T00:00:00Z')


@pytest.mark.parametrize('fault', ['edge-only', 'declaration-only', 'missing-second', 'literal-edge'])
def test_external_edges_must_exactly_agree_with_declarations_in_rdf(external_rdf, fault):
    load, ready = external_rdf
    ledger = external_ledger()
    iri = 'https://example.test/external'
    edges = [iri]
    if fault != 'edge-only':
        ledger['blockers'][iri] = external_blocker(iri)
    if fault == 'declaration-only':
        edges = []
    if fault == 'missing-second':
        other = 'https://example.test/second'
        ledger['blockers'][other] = external_blocker(other)
    load(ledger, edges, literal_edge=fault == 'literal-edge')
    assert ready() == set()


def test_valid_multiple_external_edges_and_lapsed_generation_in_rdf(external_rdf):
    load, ready = external_rdf
    ledger = external_ledger()
    ledger['generation'] = 2
    ledger['gates'] = [dict(who='lead', reason='accept', actor='owner',
                            created_at='2020-01-01T00:00:00Z',
                            recheck_at='2020-01-01T00:00:00Z', lapse_generation=2)]
    iris = ['https://example.test/one', 'https://example.test/two']
    ledger['blockers'] = {iri: external_blocker(iri) for iri in iris}
    load(ledger, iris)
    assert ready() == {'test-external'}


@pytest.mark.parametrize('generation', [1, -1, True, '0', 0.0, 2**64])
def test_malformed_or_future_lapse_generation_stays_held_in_rdf(external_rdf, generation):
    load, ready = external_rdf
    ledger = external_ledger()
    ledger['gates'] = [dict(who='lead', reason='accept', actor='owner',
                            created_at='2020-01-01T00:00:00Z',
                            recheck_at='2020-01-01T00:00:00Z', lapse_generation=generation)]
    load(ledger)
    assert ready() == set()


@pytest.mark.parametrize('fault', ['blocker-extra', 'blocker-missing', 'blocker-key',
                                   'event-extra', 'event-generation', 'event-id'])
def test_partial_blocker_and_event_encodings_do_not_authorize(external_rdf, fault):
    load, ready = external_rdf
    ledger = external_ledger()
    iri = 'https://example.test/external'
    blocker = external_blocker(iri)
    if fault.startswith('blocker'):
        ledger['blockers'][iri] = blocker
        if fault == 'blocker-extra':
            blocker['unsupported'] = True
        elif fault == 'blocker-missing':
            blocker.pop('ask')
        else:
            blocker['iri'] = 'https://example.test/other'
    else:
        event = dict(event_id='seeds:unlock:test-external:0', issue_id='test-external',
                     assignee=None, ready_generation=0, observed_at='2020-01-01T00:00:00Z', receipt=None)
        ledger['events'] = [event]
        if fault == 'event-extra':
            event['unsupported'] = True
        elif fault == 'event-generation':
            event['ready_generation'] = True
        else:
            event['issue_id'] = 'another-item'
    load(ledger, [iri] if fault.startswith('blocker') else [])
    assert ready() == set()


def test_external_edge_agreement_is_graph_local(external_rdf):
    load, ready = external_rdf
    iri = 'https://example.test/external'
    declared = external_ledger()
    declared['blockers'][iri] = external_blocker(iri)
    # Neither graph is complete: declarations in main cannot borrow eph edges.
    load(declared)
    load(external_ledger(), [iri], graph=G + '#seeds-ephemeral')
    assert ready() == set()


@pytest.mark.parametrize('fault', [None, 'duplicate', 'future', 'receipt-type'])
def test_supported_unlock_event_and_malformed_variants(external_rdf, fault):
    load, ready = external_rdf
    ledger = external_ledger()
    ledger['generation'] = 1
    event = dict(event_id='seeds:unlock:test-external:1', issue_id='test-external',
                 ready_generation=1, observed_at='2020-01-01T00:00:00Z', assignee=None, receipt=None)
    ledger['events'] = [event]
    if fault == 'duplicate':
        ledger['events'].append(dict(event))
    elif fault == 'future':
        event['ready_generation'] = 2
        event['event_id'] = 'seeds:unlock:test-external:2'
    elif fault == 'receipt-type':
        event['receipt'] = 7
    load(ledger)
    assert ready() == ({'test-external'} if fault is None else set())


def test_readiness_refuses_full_wire_bound_with_many_external_edges(monkeypatch):
    ledger = json.dumps(external_ledger())
    wire = [dict(id='test-many', graph=G, evidence='eligible', externalState=ledger,
                 externalEdge=f'https://example.test/{i}', externalEdgeIsIri=True)
            for i in range(1000)]
    monkeypatch.setattr(seeds_plate, '_query', lambda *a: answer(wire))
    with pytest.raises(ValueError, match='readiness'):
        seeds_plate.unblocked_ids(PROOF, [dict(id='test-many', status='in_progress')])


def test_duplicate_json_keys_do_not_authorize_readiness(monkeypatch):
    wire = [dict(id='test-dup', graph=G, evidence='eligible', externalState=
                 '{"version":1,"blockers":{},"managed_status":false,"generation":1,"generation":0,"events":[]}')]
    monkeypatch.setattr(seeds_plate, '_query', lambda *a: answer(wire))
    assert seeds_plate.unblocked_ids(PROOF, [dict(id='test-dup', status='in_progress')]) == set()


@pytest.mark.parametrize("versions,expected", [([17], 17), ([], None), ([True], None),
                                               ([17, 18], None)])
def test_crew_anchor_publishes_roster_revision_without_show(tmp_path, monkeypatch, versions, expected):
    from shantytown import cli, plate_publish
    from shantytown.tmux import NullPanes

    (tmp_path / "crew").mkdir()
    (tmp_path / "crew/worker.json").write_text(json.dumps({"role": "worker"}))
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(cli, "_tracker", lambda *a, **kw: tracker)
    monkeypatch.setattr(cli, "Tmux", lambda *a, **kw: NullPanes())
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    monkeypatch.setattr(tracker, "_bd", lambda *a: pytest.fail("unexpected SDK read"))
    monkeypatch.setattr(tracker, "directive_rows", lambda rows: rows)
    monkeypatch.setattr(seeds_plate, "external_blocked_ids", lambda *a, **kw: set())
    calls = []

    def query(proof, query, timeout):
        calls.append(query)
        subject = dict(subject=seeds_plate.SEEDS + "item/test-held", graph=G)
        if len(calls) == 1:
            return answer([subject])
        rows = fields()
        predicate = seeds_plate.SCHEMA + "version"
        if predicate in query:
            rows.extend(dict(subject, predicate=predicate, value=v) for v in versions)
        return answer(rows)

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert cli.main(["--root", str(tmp_path), "--backend", "seeds",
                     "anchor", "worker", "--json"]) == 0
    assert len(calls) == 2
    data = json.loads(plate_publish.plate_path(tmp_path, "worker").read_text())
    assert (data["item"], data["source"], data["revision"], data["tx"]) == (
        "test-held", "anchor", expected, None)


@pytest.mark.parametrize("changes", [1, 2])
def test_hook_read_survives_concurrent_writes_within_the_repair_allowance(monkeypatch, changes):
    """aegis-a5pr: a Stop read (2 restart tokens) used to survive ONE mid-read
    change; the second raised 'retry budget reached' and every plate read UNKNOWN."""
    from shantytown import owner_display_cache
    monkeypatch.setattr(owner_display_cache, "single_attempt", lambda: True)
    monkeypatch.setattr(seeds_plate, "_query", lambda *a, **k: answer(fields()))
    entity = seeds_plate.SEEDS + "item/test-held"
    calls = []

    def certify(*args):
        calls.append(1)
        if len(calls) <= changes:
            raise seeds_plate.seeds_read_cache.EntityChanges({entity}, ("store", 10 + len(calls)))
    monkeypatch.setattr(seeds_plate.seeds_read_cache, "certify_projection", certify)
    result = seeds_plate.owner_rows(PROOF, "worker", capacity=True)
    assert result.complete, result.caveat
    assert len(calls) == changes + 1


def test_hook_read_past_the_repair_allowance_is_a_consistency_move_not_a_restart(monkeypatch):
    from shantytown import owner_display_cache
    monkeypatch.setattr(owner_display_cache, "single_attempt", lambda: True)
    monkeypatch.setattr(seeds_plate, "_query", lambda *a, **k: answer(fields()))
    entity = seeds_plate.SEEDS + "item/test-held"
    calls = []

    def certify(*args):
        calls.append(1)
        raise seeds_plate.seeds_read_cache.EntityChanges({entity}, ("store", 10 + len(calls)))
    monkeypatch.setattr(seeds_plate.seeds_read_cache, "certify_projection", certify)
    result = seeds_plate.owner_rows(PROOF, "worker", capacity=True)
    assert not result.complete
    assert owner_display_cache.CONSISTENCY_MOVED in result.caveat
    assert "retry budget" in result.caveat
    # Default 3 recovery tokens: the pass plus 2 repairs, then the third change
    # exhausts them. No restart of the whole read inside a hook.
    assert len(calls) == 3
    assert not owner_display_cache._shared_refusal(owner_display_cache._Incomplete(result))


def test_hundred_owned_items_share_bindings_and_keep_legacy_order(monkeypatch):
    from rdflib import Dataset, Literal, RDF, URIRef

    plate = seeds_plate
    dataset = Dataset()
    graph = dataset.graph(URIRef(G))
    owner = URIRef(plate.SEEDS + "principal/worker")
    for i in range(101):
        # Sparse fields before identifier in FIELDS affect first-seen order.
        extra = {"spec_version": "v1"} if i % 4 == 1 else {}
        for row in fields(f"test-{i:03}", **extra):
            subject = URIRef(row["subject"])
            value = Literal(row["value"])
            if row["value"] == "worker":
                value = owner if i < 100 else Literal("other")
            graph.add((subject, URIRef(row["predicate"]), value))
        graph.add((subject, RDF.type, URIRef(plate.SCHEMA + "Action")))

    queries = []

    def execute(proof, query, timeout):
        queries.append(query)
        return answer([{k: v.toPython() for k, v in row.asdict().items()}
                       for row in dataset.query(query)])

    monkeypatch.setattr(plate.seeds_read_cache, "certify_projection", lambda *a: None)
    monkeypatch.setattr(plate, "_query", execute)
    actual = plate.owner_rows(PROOF, "worker").exact()
    candidate, projection = queries
    assert f"VALUES ?o {{ \"worker\" <{owner}> }}" in candidate
    assert all(q.endswith("LIMIT 10000") for q in queries)
    assert projection.count("VALUES ?s") == 1
    assert projection.count(plate.SEEDS + "item/") == 100

    def legacy(proof, query, timeout):
        if "?predicate" in query:
            bindings = query.split("VALUES ?s {", 1)[1].split("}", 1)[0]
            arms = [
                f"{{ VALUES ?s {{ {bindings} }} GRAPH <{G}> {{ ?s <{p}> ?value }} "
                f'BIND("{G}" AS ?graph) BIND("{p}" AS ?predicate) }}'
                for p in plate.FIELDS
            ]
            query = ("SELECT (STR(?s) AS ?subject) ?graph ?predicate ?value WHERE { "
                     + " UNION ".join(arms) + " } LIMIT 10000")
        return execute(proof, query, timeout)

    monkeypatch.setattr(plate, "_query", legacy)
    assert len(actual) == 100
    assert actual == plate.owner_rows(PROOF, "worker").exact()
