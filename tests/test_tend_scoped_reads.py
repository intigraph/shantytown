"""Read metadata and caller identity preserve tend's uncertainty contract."""
import json
import os
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shantytown import cli, config, operator_policy, seeds_plate
from shantytown.answer import Answer
from shantytown.query_identity import declared_query_identity, current_query_identity, sdk_subprocess_options
from shantytown.sd import StoreProof

G = 'https://example.test/project/test'
PROOF = StoreProof('--quipu', None, 'https://example.test', 'test', G)
NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


def row(id, **fields):
    return dict({'subject': seeds_plate.SEEDS + 'item/' + id, 'graph': G, 'id': id}, **fields)


def wire(monkeypatch, rows):
    monkeypatch.setattr(seeds_plate, '_query', lambda *a: dict(rows=rows, count=len(rows), truncated=False))


def test_count_preserves_defer_boundaries_without_payload_hydration(monkeypatch):
    wire(monkeypatch, [row('test-work-a'), row('test-work'),
                      row('test-due', due='2026-01-02T00:00:00Z'),
                      row('test-future', due='2026-01-02T00:00:01Z')])
    assert seeds_plate.ready_count(PROOF, now=NOW) == 3
    wire(monkeypatch, [])
    assert seeds_plate.ready_count(PROOF, now=NOW) == 0


@pytest.mark.parametrize('fault', [dict(due='bad'), dict(due='2026-01-02'),
                                    dict(due='2026-01-02T00:00:00Z', legacy_due='2026-01-03T00:00:00Z'),
                                    dict(subject='https://example.test/foreign'), dict(graph=G+'foreign')])
def test_malformed_count_is_unknown(monkeypatch, fault):
    wire(monkeypatch, [row('test-work', **fault)])
    with pytest.raises(ValueError):
        seeds_plate.ready_count(PROOF, now=NOW)


def test_shadowed_id_is_unknown(monkeypatch):
    wire(monkeypatch, [row('test-work'), row('test-work', graph=G+'#seeds-ephemeral')])
    with pytest.raises(ValueError, match='ambiguous'):
        seeds_plate.ready_count(PROOF, now=NOW)


def test_tend_context_declares_read_caller_preserves_write_actor(monkeypatch):
    monkeypatch.setenv('QUIPU_AGENT', 'worker')
    monkeypatch.setenv('SHANTY_AGENT', 'worker')
    monkeypatch.setenv('SEEDS_ACTOR', 'operator')
    seen = []
    monkeypatch.setattr(cli, '_tend_status', lambda a: seen.append((current_query_identity(), os.environ['QUIPU_AGENT'])) or 0)
    assert cli._cmd_tend(SimpleNamespace(retire=False, unretire=False, install=False, uninstall=False, status=True)) == 0
    assert seen == [(None, 'worker')]
    assert os.environ['QUIPU_AGENT'] == 'worker'
    assert os.environ['SHANTY_AGENT'] == 'worker'
    assert os.environ['SEEDS_ACTOR'] == 'operator'


def test_identity_restored_on_error(monkeypatch):
    monkeypatch.delenv('QUIPU_AGENT', raising=False)
    with pytest.raises(ValueError), declared_query_identity('st-tend'):
        raise ValueError('failed read')
    assert 'QUIPU_AGENT' not in os.environ


def test_native_header_matches_sdk_service_identity(monkeypatch):
    monkeypatch.delenv("QUIPU_AGENT", raising=False)
    seen = []
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, size): return json.dumps(dict(rows=[], count=0, truncated=False)).encode()
    monkeypatch.setattr(seeds_plate, 'urlopen', lambda request, timeout: seen.append(request.get_header('X-quipu-agent')) or Response())
    monkeypatch.setenv('SEEDS_AGENT_NAME', 'worker')
    with declared_query_identity(None, source='st-tend', operation='tend'):
        seeds_plate.ready_count(PROOF, now=NOW)
    # Both the watermark request and fallback projection retain attribution.
    assert seen == ['worker', 'worker']


def test_active_projection_is_owner_scoped_not_open_unassigned(monkeypatch):
    from shantytown.sd import SdTracker
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix='test')
    monkeypatch.setattr(tracker, 'prove_store', lambda: PROOF)
    monkeypatch.setattr(seeds_plate, 'uses_native_schema', lambda *a, **k: True)
    monkeypatch.setattr(seeds_plate, 'owner_shape_supported', lambda *a, **k: True)
    base = dict(id='test-active', title='work', status='in_progress', assignee='worker', priority=1, created_at='2026-01-01T00:00:00Z')
    inverse = {v:k for k,v in seeds_plate.FIELDS.items()}
    fields = [dict(subject=seeds_plate.SEEDS+'item/test-active', graph=G, predicate=inverse[k], value=v) for k,v in base.items()]
    seen = []
    monkeypatch.setattr(seeds_plate, '_query', lambda p,q,t: seen.append(q) or dict(rows=fields, count=len(fields), truncated=False))
    assert tracker.active_rows(['worker']).exact()[0]['id'] == 'test-active'
    # Status vocabulary also appears in the inline admission counterexample;
    # candidate leaves must still select only active work.
    assert '"in_progress" . ' in seen[0] and '"open" . ' not in seen[0]
    assert 'FILTER(STR(?owner) != "")' not in seen[0]


def test_active_barrier_is_fresh_on_every_call(monkeypatch):
    from shantytown import feed_check
    from shantytown.sd import SdTracker
    from shantytown.answer import Answer
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix='test')
    reg = SimpleNamespace(all=lambda: Answer.complete_read([SimpleNamespace(name='worker',role='worker')], how='fixture'))
    calls = []
    monkeypatch.setattr(feed_check, '_br_tracker', lambda *a: tracker)
    monkeypatch.setattr(tracker, 'active_rows', lambda owners: calls.append(owners) or Answer.complete_read([{'id': 'test-'+str(len(calls))}], how='fixture'))
    assert feed_check.tend_active(None,reg) == [{'id':'test-1'}]
    assert feed_check.tend_active(None,reg) == [{'id':'test-2'}]
    assert calls == [['worker'], ['worker']]


def test_projection_failure_never_falls_back_to_legacy(monkeypatch):
    from shantytown import feed_check
    from shantytown.sd import SdTracker
    from shantytown.answer import Answer
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix='test')
    reg = SimpleNamespace(all=lambda: Answer.complete_read([], how='fixture'))
    monkeypatch.setattr(feed_check, '_br_tracker', lambda *a: tracker)
    monkeypatch.setattr(tracker, 'active_rows', lambda *a: (_ for _ in ()).throw(ValueError('unreadable')))
    monkeypatch.setattr(feed_check,'bd_in_progress', lambda *a, **k: pytest.fail('legacy fallback'))
    with pytest.raises(ValueError,match='unreadable'):
        feed_check.tend_active(None,reg)


def test_legacy_ready_reader_does_not_add_active_reads(monkeypatch):
    from shantytown import feed_check
    monkeypatch.setattr(feed_check, '_br_tracker', lambda *a: None)
    monkeypatch.setattr(feed_check, 'bd_cwd', lambda *a: None)
    monkeypatch.setattr(feed_check, '_bd_ready', lambda *a, **kw: [{'id':'test-ready'}])
    monkeypatch.setattr(feed_check, 'bd_in_progress', lambda *a, **kw: pytest.fail('unexpected active read'))
    assert feed_check.tend_ready(None,None,['worker']) == [{'id':'test-ready'}]


def test_tend_retains_priority_creation_id_order_and_missing_is_unknown():
    from shantytown.sd import SdTracker, StoreUnproven
    rows = [dict(id='test-new', priority=1, created_at='2026-01-02T00:00:00Z'),
            dict(id='test-old', priority=1, created_at='2026-01-01T00:00:00Z'),
            dict(id='test-urgent', priority=0, created_at='2026-01-02T00:00:00Z')]
    assert [r['id'] for r in SdTracker._tend_order(rows)] == ['test-urgent','test-old','test-new']
    with pytest.raises(StoreUnproven):
        SdTracker._tend_order([dict(id='test-missing',priority=0)])


def test_identity_only_reaches_sdk_children(monkeypatch):
    monkeypatch.setenv("QUIPU_AGENT", "worker")
    assert sdk_subprocess_options() == {}
    with declared_query_identity("st-tend"):
        assert sdk_subprocess_options()["env"]["QUIPU_AGENT"] == "st-tend"
        assert os.environ["QUIPU_AGENT"] == "worker"
        with declared_query_identity("nested"):
            assert current_query_identity() == "nested"
        assert current_query_identity() == "st-tend"
    assert current_query_identity() is None


@pytest.mark.real_store
def test_sdk_transport_attaches_context_without_replacing_write_actor(monkeypatch):
    from shantytown import sd
    tracker = sd.SdTracker(quipu=PROOF.quipu_url, prefix='test')
    monkeypatch.setattr(tracker, 'prove_store', lambda: PROOF)
    monkeypatch.setenv('SHANTY_AGENT', 'worker')
    monkeypatch.setenv('QUIPU_AGENT', 'worker')
    seen = []
    def run(cmd, **options):
        seen.append((cmd, options))
        return SimpleNamespace(returncode=0, stdout='[]', stderr='')
    monkeypatch.setattr(sd.subprocess, 'run', run)
    with declared_query_identity('st-tend'):
        tracker._bd_in(None, 'ready', '--json')
        assert os.environ['QUIPU_AGENT'] == 'worker'
    tracker._bd_in(None, 'ready', '--json')
    assert seen[0][1]['env']['QUIPU_AGENT'] == 'worker'
    assert seen[0][0][seen[0][0].index('--actor') + 1] == 'worker'
    assert seen[1][1]['env']['QUIPU_AGENT'] == 'worker'


def test_ready_work_count_excludes_actual_message_titles_in_native_query(monkeypatch):
    rdflib = pytest.importorskip("rdflib")
    dataset = rdflib.Dataset()
    graph = dataset.graph(rdflib.URIRef(G))
    titles = ["inbox: message", " mail: legacy", "  inbox: spaced", "mail: old", "real work", "Inbox messages must not live on the board"]
    for index, title in enumerate(titles):
        subject = rdflib.URIRef(seeds_plate.SEEDS + "item/test-" + str(index))
        for predicate, value in [(rdflib.RDF.type, rdflib.URIRef(seeds_plate.SCHEMA + "Action")),
                (rdflib.URIRef(seeds_plate.SEEDS + "ontology/status"), rdflib.Literal("open")),
                (rdflib.URIRef(seeds_plate.SCHEMA + "identifier"), rdflib.Literal("test-" + str(index))),
                (rdflib.URIRef(seeds_plate.SCHEMA + "name"), rdflib.Literal(title))]:
            graph.add((subject, predicate, value))
    # A real work item with the inbox label must remain counted.
    graph.add((subject, rdflib.URIRef(seeds_plate.SCHEMA + "keywords"), rdflib.Literal("inbox")))
    def query(proof, text, timeout):
        rows = [{str(key): str(value) for key, value in row.asdict().items()} for row in dataset.query(text)]
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.ready_count(PROOF, now=NOW) == 2


def test_ready_work_count_filters_messages_on_legacy_adapter(monkeypatch):
    from shantytown import feed_check
    rows = [dict(title=title) for title in ("inbox: note", " mail: note", "real work")]
    adapter = SimpleNamespace(tracker=None, ready=lambda: Answer.complete_read(rows, how="fixture"))
    monkeypatch.setattr(feed_check, "TrackerAdapter", lambda *args: adapter)
    assert cli._ready_count(None, None) == 1


def test_ready_count_honours_legacy_and_current_blocking_edges(monkeypatch):
    rdflib = pytest.importorskip("rdflib")
    dataset = rdflib.Dataset()
    graph = dataset.graph(rdflib.URIRef(G))
    schema = rdflib.Namespace(seeds_plate.SCHEMA)
    items = rdflib.Namespace(seeds_plate.SEEDS + "item/")
    status = rdflib.URIRef(seeds_plate.SEEDS + "ontology/status")
    current = "https://w3id.org/intigraph/quechua/ns#blockedOn"
    legacy_namespace = "https://example.test/old#"
    policy = config.OperatorPolicy(vocabulary_aliases=(legacy_namespace,))
    monkeypatch.setattr(operator_policy, "current", lambda root=None: policy)
    legacy = legacy_namespace + "blockedOn"

    # An open prerequisite can itself be blocked by work in progress.
    for name, blocker, predicate in [
        ("child", "parent", legacy),
        ("parent", "active", legacy),
        ("other", "running", current),
        ("ready", "finished", legacy),
    ]:
        subject = items[name]
        graph.add((subject, rdflib.RDF.type, schema.Action))
        graph.add((subject, schema.identifier, rdflib.Literal(name)))
        graph.add((subject, schema.name, rdflib.Literal(name)))
        graph.add((subject, status, rdflib.Literal("open")))
        graph.add((subject, rdflib.URIRef(predicate), items[blocker]))
    for name in ("active", "running"):
        graph.add((items[name], status, rdflib.Literal("in_progress")))
    graph.add((items["finished"], status, rdflib.Literal("closed")))

    def query(proof, text, timeout):
        rows = [{str(k): str(v) for k, v in r.asdict().items()} for r in dataset.query(text)]
        assert [row["id"] for row in rows] == ["ready"]
        return dict(rows=rows, count=len(rows), truncated=False)

    monkeypatch.setattr(seeds_plate, "_query", query)
    assert seeds_plate.ready_count(PROOF, now=NOW) == 1


def test_blocked_sweeps_batch_native_dependencies_and_recheck(monkeypatch, tmp_path):
    from shantytown import feed_check, notify
    from shantytown.sd import SdTracker
    rdf = pytest.importorskip("rdflib")
    dataset = rdf.Dataset()
    shared = dataset.graph(rdf.URIRef(G))
    ephemeral = dataset.graph(rdf.URIRef(G + "#seeds-ephemeral"))
    schema = rdf.Namespace(seeds_plate.SCHEMA)
    items = rdf.Namespace(seeds_plate.SEEDS + "item/")
    status = rdf.URIRef(seeds_plate.SEEDS + "ontology/status")
    edge = rdf.URIRef(seeds_plate.BLOCKED_ON[0])
    for graph, ident, state in [(shared, "a", "blocked"), (ephemeral, "b", "blocked"),
                                (shared, "c", "open")]:
        for predicate, value in [(rdf.RDF.type, schema.Action), (schema.identifier, rdf.Literal(ident)),
                                 (schema.name, rdf.Literal(ident)), (status, rdf.Literal(state)),
                                 (schema.dateCreated, rdf.Literal("2025-01-01T00:00:00Z")),
                                 (rdf.URIRef(seeds_plate.SEEDS + "ontology/priority"), rdf.Literal(1))]:
            graph.add((items[ident], predicate, value))
    shared.add((items.a, edge, items.c))
    ephemeral.add((items.b, edge, items.a))
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix="test")
    monkeypatch.setattr(tracker, "prove_store", lambda: PROOF)
    tracker._native_projection = True
    gate_reads = []

    def sdk(*args):
        # The only per-item SDK read allowed is the exact gate ledger, and only
        # for an item that no open dependency already holds.
        if args[0] != "show" or args[2:] != ("--comments-limit", "0", "--json"):
            pytest.fail(str(args))
        gate_reads.append(args[1])
        return subprocess.CompletedProcess(args, 0, json.dumps(
            [{"id": args[1], "gates": {"status": "exact", "gates": []}}]), "")
    monkeypatch.setattr(tracker, "_bd", sdk)
    monkeypatch.setattr(feed_check, "_br_tracker", lambda *args: tracker)
    monkeypatch.setattr(feed_check, "bd_cwd", lambda reg: None)
    queries = []

    def query(proof, text, timeout):
        queries.append(text)
        return {"rows": [{str(k): v.toPython() for k, v in r.asdict().items()}
                         for r in dataset.query(text)]}

    monkeypatch.setattr(seeds_plate, "_query", query)
    notices, logs = [], []
    kwargs = dict(reg=None, panes=None, now=NOW.timestamp(), log=logs.append,
                  push=lambda reg, panes, msg: notices.append(msg) or True)
    stale = notify.BlockedStaleAlerter(tmp_path, **kwargs)
    misstatus = notify.BlockedMisstatusAlerter(tmp_path, **kwargs)
    assert sorted(stale.sweep()) == ["a", "b"], logs
    assert len(queries) == 4 and all("BLOCKED-ON-WORK" in msg for msg in notices)
    assert queries[0].index('ontology/status> "blocked"') < queries[0].index("schema.org/Action")
    shared.set((items.c, status, rdf.Literal("closed")))
    assert gate_reads == []
    assert misstatus.sweep() == ["a"], logs
    assert len(queries) == 8 and gate_reads == ["a"]
    before = json.loads(misstatus.path.read_text())
    shared.remove((items.c, status, None))
    # An unrelated mis-statused item must still alert while a's blocker is UNKNOWN.
    for graph, ident, state in [(shared, "d", "blocked"), (shared, "e", "closed")]:
        for predicate, value in [(rdf.RDF.type, schema.Action), (schema.identifier, rdf.Literal(ident)),
                                 (schema.name, rdf.Literal(ident)), (status, rdf.Literal(state)),
                                 (schema.dateCreated, rdf.Literal("2025-01-01T00:00:00Z")),
                                 (rdf.URIRef(seeds_plate.SEEDS + "ontology/priority"), rdf.Literal(1))]:
            graph.add((items[ident], predicate, value))
    shared.add((items.d, edge, items.e))
    assert misstatus.sweep() == ["d"], logs
    assert any("could not inspect a" in line and "UNKNOWN" in line for line in logs), logs
    after = json.loads(misstatus.path.read_text())
    assert after["a"] == before["a"] and "d" in after
    assert stale.sweep() == ["d"] and set(json.loads(stale.path.read_text())) >= {"a", "b"}


def test_blocked_alerts_refuse_shadow_and_cap(monkeypatch):
    candidates = [row("a"), row("a", graph=G + "#seeds-ephemeral")]
    wire(monkeypatch, candidates)
    with pytest.raises(ValueError, match="shadowed"):
        seeds_plate.blocked_alert_rows(PROOF)
    wire(monkeypatch, [row("a")] * 1001)
    with pytest.raises(ValueError, match="budget"):
        seeds_plate.blocked_alert_rows(PROOF)
