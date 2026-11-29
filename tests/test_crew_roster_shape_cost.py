"""Frozen offline store, real crew CLI: shape guard and capacity share a render."""
import json
import time
from pathlib import Path

import pytest
from rdflib import Dataset, Literal, RDF, URIRef
from shantytown import cli, seeds_plate as sp
from shantytown.sd import SdTracker, StoreProof
from shantytown.tmux import NullPanes

G = 'https://example.test/project/roster-cost'
NAMES = tuple(f'agent{i}' for i in range(14))


@pytest.mark.parametrize('kind,expected', [('active',0), ('date',0), ('lapsed',10),
    ('malformed',10), ('version',10), ('bad-date',10), ('empty',10),
    ('bad-gate',10), ('bad-event',10), ('mixed',10), ('partial',10)])
def test_native_gate_capacity_roster_and_fresh_admission(world, kind, expected):
    from shantytown.plate_capacity import capacity_partition, ensure_room, PlateFull
    data,calls,constructors,store,render = world
    graph = data.graph(URIRef(G))
    gate = dict(who='operator', reason='Decision', actor='fixture',
                created_at='2026-11-29T00:00:00Z', recheck_at='2099-12-01T00:00:00Z')
    ledger = dict(version=1, blockers={}, managed_status=True, generation=0,
                  events=[], gates=[gate])
    if kind == 'date': gate['recheck_at'] = '2099-12-01'
    if kind == 'lapsed': gate['recheck_at'] = '2000-01-01T00:00:00Z'
    if kind == 'version': ledger['version'] = 2
    if kind == 'bad-date': gate['recheck_at'] = 'tomorrow'
    if kind == 'empty': ledger['gates'] = []
    if kind == 'bad-gate': gate['who'] = ''
    if kind == 'bad-event': ledger['events'] = [{}]
    if kind == 'mixed': ledger['blockers'] = {'urn:external': {}}
    if kind == 'partial': del ledger['generation']
    for i in range(10):
        identifier = 'test-agent0' + (f'-{i}' if i else '')
        subject = URIRef(sp.SEEDS+'item/'+identifier)
        graph.remove((subject, None, None))
        graph.add((subject, RDF.type, URIRef(sp.SCHEMA+'Action')))
        for predicate,value in [(sp.SCHEMA+'identifier',identifier),
                (sp.SCHEMA+'name','Gated work'), (sp.SCHEMA+'agent','agent0'),
                (sp.SEEDS+'ontology/status','blocked'), (sp.SEEDS+'ontology/priority',1),
                (sp.SEEDS+'ontology/externalBlockerState',
                 '{' if kind == 'malformed' else json.dumps(ledger))]:
            graph.add((subject,URIRef(predicate),Literal(value)))
    agent = next(r for r in render() if r['name']=='agent0')
    assert agent['plate_size'] == expected
    assert len(agent['plate_waiting']) == 10-expected
    assert len(calls) == 3
    tracker = cli._tracker(None)
    with sp.seeds_read_cache.direct_reads():
        counted,waiting = capacity_partition(tracker,'agent0',admission=True)
        assert len(counted)==expected and len(waiting)==10-expected
        if expected:
            with pytest.raises(PlateFull): ensure_room(tracker,'agent0',candidate={'title':'New'})
        else:
            ensure_room(tracker,'agent0',candidate={'title':'New'})


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'world'
    (root / 'crew').mkdir(parents=True)
    for name in NAMES:
        (root / 'crew' / f'{name}.json').write_text(json.dumps({'role':'worker'}))
    data = Dataset()
    calls, constructors = [], []
    store = ['original']
    for name in NAMES:
        graph = data.graph(URIRef(G))
        subject = URIRef(sp.SEEDS + 'item/test-' + name)
        graph.add((subject, RDF.type, URIRef(sp.SCHEMA+'Action')))
        for predicate, value in [(sp.SCHEMA+'identifier','test-'+name),
                                 (sp.SCHEMA+'name','Frozen work'),
                                 (sp.SCHEMA+'agent',name),
                                 (sp.SEEDS+'ontology/status','in_progress'),
                                 (sp.SEEDS+'ontology/priority',1)]:
            graph.add((subject, URIRef(predicate), Literal(value)))
    class Response:
        status = 200
        def __init__(self,value): self.value = value
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,size): return json.dumps(self.value).encode()[:size]
    def send(request,timeout):
        assert request.get_method() == 'POST'
        assert request.full_url == 'https://example.test/'+store[0]+'/query'
        text = json.loads(request.data)['query']
        calls.append(text)
        result = data.query(text)
        if text.startswith('ASK'):
            return Response({'result':bool(result.askAnswer)})
        rows = [{str(k): v.toPython() if isinstance(v, Literal) else str(v)
                 for k, v in row.asdict().items()} for row in result]
        return Response({'rows':rows,'count':len(rows),'truncated':False})
    original = sp._unsupported_owner_branches
    def construct(*args):
        start = time.perf_counter_ns()
        result = original(*args)
        constructors.append(time.perf_counter_ns()-start)
        return result
    def tracker(_args):
        t = SdTracker(quipu='https://example.test', prefix='test')
        t.prove_store = lambda: StoreProof(
            '--quipu',None,'https://example.test/'+store[0],'test',G)
        t._native_projection = True
        t._bd = lambda *a: pytest.fail('whole-board/SDK fallback escaped')
        return t
    monkeypatch.setattr(cli,'_tracker',tracker)
    monkeypatch.setattr(cli,'Tmux',lambda *a,**kw:NullPanes())
    monkeypatch.setattr(sp,'urlopen',send)
    monkeypatch.setattr(sp,'_unsupported_owner_branches',construct)
    def render():
        calls.clear();constructors.clear()
        # Query-only measurement uses the normal direct-read admission. No
        # cache hits or mocked projection certification can hide extra I/O.
        with sp.seeds_read_cache.direct_reads():
            assert cli.main(['--root',str(root),'--backend','seeds','crew','--local',
                             '--json','--no-priority-advice']) == cli.OK
        answer = json.loads(capsys.readouterr().out)
        with capsys.disabled():
            print(json.dumps({'requests':len(calls),'constructors':len(constructors),
                              'constructor_ns':sum(constructors),
                              'query_bytes':sum(len(q.encode()) for q in calls)}))
        return answer['agents']
    yield data, calls, constructors, store, render
    data.close()


def test_actual_roster_render_has_one_fused_guard_no_per_owner_amplification(world):
    data,calls,constructors,store,render = world
    rows = render()
    assert {r['name'] for r in rows} == set(NAMES)
    assert all(r['plate_size']==1 for r in rows)
    assert not any(q.startswith('ASK') for q in calls)
    assert sum('unsupported-owner-status' in q for q in calls)==1
    assert len(constructors)==1
    assert len(calls)==3  # guarded candidates, fields, one roster-wide blocker read


@pytest.mark.parametrize('bad',[None,Literal('future'),URIRef('urn:status:open'),Literal('open',lang='en')])
def test_new_render_revalidates_changed_store_and_refuses_bad_status(world,bad):
    data,calls,constructors,store,render = world
    assert all(r['plate_size']==1 for r in render())
    subject = URIRef(sp.SEEDS+'item/test-agent0')
    graph = data.graph(URIRef(G))
    predicate = URIRef(sp.SEEDS+'ontology/status')
    graph.remove((subject,predicate,None))
    if bad is not None: graph.add((subject,predicate,bad))
    store[0] = 'replacement'
    assert all(r['plate_size'] is None for r in render())
    assert calls  # fresh revalidation, never stale positive admission


def test_fused_and_separate_shape_observations_render_identical_rows(world,monkeypatch):
    data,calls,constructors,store,render = world
    original = sp.RenderShapeReads.__init__
    def separate(self,**kwargs):
        original(self,inline_roster=False)
    with monkeypatch.context() as before:
        before.setattr(sp.RenderShapeReads,'__init__',separate)
        baseline = render()
        assert len(calls)==4 and sum(q.startswith('ASK') for q in calls)==1
    current = render()
    assert current == baseline
    assert len(calls)==3 and not any(q.startswith('ASK') for q in calls)


def test_external_dependency_waits_visible_without_per_owner_query(world):
    data,calls,constructors,store,render = world
    graph=data.graph(URIRef(G))
    blocker=URIRef(sp.SEEDS+'item/blocker')
    graph.add((blocker,RDF.type,URIRef(sp.SCHEMA+'Action')))
    graph.add((blocker,URIRef(sp.SCHEMA+'identifier'),Literal('blocker')))
    graph.add((blocker,URIRef(sp.SCHEMA+'name'),Literal('Blocking work')))
    graph.add((blocker,URIRef(sp.SEEDS+'ontology/priority'),Literal(1)))
    graph.add((blocker,URIRef(sp.SEEDS+'ontology/status'),Literal('open')))
    graph.add((blocker,URIRef(sp.SCHEMA+'agent'),Literal('another-owner')))
    for name in NAMES:
        graph.add((URIRef(sp.SEEDS+'item/test-'+name),URIRef(sp.BLOCKED_ON[0]),blocker))
    rows=render()
    assert all(r['plate_size']==0 for r in rows)
    assert all(r['plate_waiting']==['test-'+r['name']] for r in rows)
    assert len(calls)==3
    # A blocker held by the same owner remains actionable for that owner.
    graph.set((blocker,URIRef(sp.SCHEMA+'agent'),Literal(NAMES[0])))
    rows=render()
    assert next(r for r in rows if r['name']==NAMES[0])['plate_size']==2
    graph.set((blocker,URIRef(sp.SEEDS+'ontology/status'),Literal('closed')))
    assert all(r['plate_size']==1 for r in render())
    # Contradictory lifecycle evidence cannot prove spare capacity.
    graph.set((blocker,URIRef(sp.SCHEMA+'agent'),Literal('another-owner')))
    graph.add((blocker,URIRef(sp.SEEDS+'ontology/status'),Literal('open')))
    assert all(r['plate_size']==1 for r in render())
