"""Deferral candidates stay complete or UNKNOWN without SDK hydration."""
import pytest
from shantytown import seeds_plate
from shantytown.answer import PartialAnswer
from shantytown.sd import SdTracker, StoreProof

G = 'https://example.test/graph'
PROOF = StoreProof('--quipu', None, 'https://example.test', 'test', G)
S = seeds_plate.SEEDS + 'item/test-one'

def wire(**overrides):
    row = dict(id='test-one', title='held', status='deferred', priority=1,
               created_at='2026-10-01T00:00:00Z', notes='resume_when: closed:test-two')
    row.update(overrides)
    fields = {**seeds_plate.FIELDS, seeds_plate.SEEDS + 'ontology/notes': 'notes'}
    inverse = {v: k for k, v in fields.items()}
    return [dict(subject=S, graph=G, predicate=inverse[k], value=v)
            for k, v in row.items() if v is not None]

def project(monkeypatch, fields, candidates=None):
    calls=[]
    def query(proof, q, timeout):
        calls.append(q)
        assert '?s ?p ?o' not in q and 'FILTER(?p' not in q
        rows = fields if 'AS ?predicate' in q else candidates or [dict(subject=S, graph=G)]
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    return seeds_plate.deferred_rows(PROOF), calls

def test_condition_notes_and_dated_open_preserved(monkeypatch):
    for status in ('deferred', 'open'):
        answer, calls = project(monkeypatch, wire(status=status, defer_until='2026-10-11T00:00:00Z'))
        row=answer.exact()[0]
        assert row['notes']=='resume_when: closed:test-two'
        assert row['status']==status and row['defer_until']=='2026-10-11T00:00:00Z'
        assert len(calls)==7
        assert G+'#seeds-ephemeral' in calls[-1]

@pytest.mark.parametrize('changed', [dict(status='closed'), dict(status='open'),
                                    dict(priority=True), dict(notes=5), dict(created_at=None)])
def test_invalid_or_changed_candidates_unknown(monkeypatch, changed):
    answer,_=project(monkeypatch, wire(**changed))
    with pytest.raises(PartialAnswer): answer.exact()

@pytest.mark.parametrize('where', ['candidate', 'field', 'duplicate'])
def test_shadow_or_ambiguous_note_unknown(monkeypatch, where):
    fields=wire(); candidates=[dict(subject=S, graph=G)]
    if where=='candidate': candidates.append(dict(subject=S, graph=G+'#seeds-ephemeral'))
    elif where=='field': fields.append(dict(fields[0], graph=G+'#seeds-ephemeral'))
    else: fields.append(dict(fields[-1], value='resume_when: closed:test-other'))
    answer,_=project(monkeypatch,fields,candidates)
    with pytest.raises(PartialAnswer): answer.exact()

def test_native_failure_never_falls_back(monkeypatch):
    tracker=SdTracker(quipu=PROOF.quipu_url,prefix='test')
    monkeypatch.setattr(tracker,'prove_store',lambda:PROOF)
    monkeypatch.setattr(tracker,'_use_remote_projection',lambda:True)
    calls=[]
    def fail(*args): calls.append(args); raise ValueError('unreadable')
    monkeypatch.setattr(seeds_plate,'_query',fail)
    monkeypatch.setattr(tracker,'_bd',lambda *args:pytest.fail('SDK fallback escaped'))
    with pytest.raises(PartialAnswer):tracker.deferred_rows().exact()
    assert len(calls)==1

def test_empty_success_and_native_adapter(monkeypatch):
    tracker=SdTracker(quipu=PROOF.quipu_url,prefix='test')
    monkeypatch.setattr(tracker,'prove_store',lambda:PROOF)
    monkeypatch.setattr(tracker,'_use_remote_projection',lambda:True)
    monkeypatch.setattr(seeds_plate,'_query',lambda *a:dict(rows=[],count=0,truncated=False))
    monkeypatch.setattr(tracker,'_bd',lambda *a:pytest.fail('hydration escaped'))
    assert tracker.deferred_rows().exact()==[]
def test_original_ask_candidates_are_scoped_without_description(monkeypatch):
 calls=[]
 def query(proof,q,timeout):
  calls.append(q)
  return dict(rows=wire(status='open',notes='operator_quote: Data\noperator_ask_at: 2026-10-05T12:00:00Z\noperator_source: original') if 'AS ?predicate' in q else [dict(subject=S,graph=G)])
 monkeypatch.setattr(seeds_plate,'_query',query)
 rows=seeds_plate.deferred_rows(PROOF,include_asks=True).exact()
 assert rows[0]['status']=='open' and any('CONTAINS(?markerNotes, "operator_quote:")' in q for q in calls)
 assert all('description' not in q and '?s ?p ?o' not in q for q in calls)
def test_gate_target_metadata_closed_and_batch_bound(monkeypatch):
 calls=[]
 def query(proof,q,timeout):
  calls.append(q)
  return dict(rows=wire(status='closed') if 'AS ?predicate' in q else [dict(subject=S,graph=G)])
 monkeypatch.setattr(seeds_plate,'_query',query)
 assert seeds_plate.deferred_rows(PROOF,target_ids=['test-one']).exact()[0]['status']=='closed'
 assert S in calls[0] and '"deferred"' not in calls[0]
 with pytest.raises(PartialAnswer):seeds_plate.deferred_rows(PROOF,target_ids=['x']*26).exact()
 assert len(calls)==2

@pytest.mark.parametrize('target_status,expected', [('blocked', 1), ('open', 0), ('closed', 0), (None, 0)])
def test_status_only_blocked_waiter_native_tend_once_across_restart(monkeypatch, tmp_path, target_status, expected):
    from datetime import datetime, timezone
    from shantytown import notify, feed_check
    now = datetime(2026, 10, 13, 16, tzinfo=timezone.utc)
    tracker = SdTracker(quipu=PROOF.quipu_url, prefix='test')
    monkeypatch.setattr(tracker, 'prove_store', lambda: PROOF)
    monkeypatch.setattr(tracker, '_use_remote_projection', lambda: True)
    monkeypatch.setattr(tracker, '_bd', lambda *a: pytest.fail('SDK fallback escaped'))
    target = seeds_plate.SEEDS + 'item/test-two'
    candidate_queries = []
    def query(proof, q, timeout):
        is_target = target in q
        if 'AS ?predicate' in q:
            if is_target:
                fields = wire(id='test-two', status=target_status, notes='repo: same', updated_at=now.isoformat())
                for field in fields:
                    field['subject'] = target
            else:
                fields = wire(status='blocked', notes='repo: same\nresume_when: closed:test-two')
            return dict(rows=fields, count=len(fields), truncated=False)
        if not is_target:
            candidate_queries.append(q)
            assert ' UNION ' not in q
        found = [] if is_target and target_status is None else [dict(subject=target if is_target else S, graph=G)]
        return dict(rows=found, count=len(found), truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    monkeypatch.setattr(feed_check, 'backend_adapter', lambda *a: tracker)
    candidates = tracker.backstop_rows().exact()
    assert candidates[0]['status'] == 'blocked'
    assert candidates[0]['labels'] == [] and candidates[0]['defer_until'] is None
    calls = []
    # The administrator comes from crew cards (aegis-oo2); this test has none.
    monkeypatch.setattr(notify, 'backstop_administrator', lambda *a: 'admin-a')
    for _ in range(3):
        alert = notify.DeferralAlerter(tmp_path, None, None, now=now,
                                     push=lambda *a: calls.append(a[-1]) or 'sattler')
        alert.sweep()
    assert len(calls) == expected
    if expected:
        assert 'test-one -> test-two' in calls[0] and 'gate target is deferred/blocked' in calls[0]
    assert len(candidate_queries) == 4 * 12
    assert any('"blocked"' in q and 'CONTAINS(?markerNotes, "resume_when:")' in q
               for q in candidate_queries)


def test_a_typed_due_date_is_read_not_refused(monkeypatch):
    """aegis-qc2, measured 2026-10-16: every item with an ical:due (typed
    xsd:dateTime) made the deferral read refuse, so the sweep never summarized."""
    typed = {'datatype': 'http://www.w3.org/2001/XMLSchema#dateTime',
             'value': '2026-10-30T05:30:08Z'}
    answer, _ = project(monkeypatch, wire(due_at=typed))
    assert answer.exact()[0]['due_at'] == '2026-10-30T05:30:08Z'


def test_other_typed_fields_still_refuse_and_name_the_field(monkeypatch):
    typed = {'datatype': 'http://www.w3.org/2001/XMLSchema#string', 'value': 'held'}
    answer, _ = project(monkeypatch, wire(title=typed))
    with pytest.raises(PartialAnswer, match='unsupported typed deferral field: title'):
        answer.exact()


def test_backstop_splits_candidate_union_without_losing_classes(monkeypatch):
    """The measured 16-arm candidate times out; each arm completes on its own.
    Asks and gates share one notes scan per (graph, status) (aegis-zknv): 12 arms."""
    candidates = []
    hydrated = []
    def query(proof, q, timeout):
        if 'AS ?predicate' in q:
            hydrated.append(q)
            return dict(rows=wire(), count=len(wire()), truncated=False)
        if ' UNION ' in q:
            raise ValueError('measured candidate UNION execution budget')
        candidates.append(q)
        # A deferred item can also have several dates/notes: duplicate matches
        # retain a single hydrated item, with both graphs still interrogated.
        return dict(rows=[dict(subject=S, graph=G)], count=1, truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    assert seeds_plate.deferred_rows(PROOF, include_asks=True).exact()[0]['id'] == 'test-one'
    assert len(candidates) == 12 and len(hydrated) == 1
    assert all(len(q.encode()) < 700 for q in candidates)
    for graph in (G, G + '#seeds-ephemeral'):
        scoped = [q for q in candidates if f'GRAPH <{graph}>' in q]
        assert len(scoped) == 6
        assert any('"deferred"' in q for q in scoped)
        for predicate in ('scheduledTime', 'deferUntil'):
            assert any('"open"' in q and predicate in q for q in scoped)
        for status in ('open', 'blocked', 'in_progress'):
            assert any(f'"{status}"' in q and 'operator_quote:' in q for q in scoped)
        for status in ('open', 'blocked'):
            assert any(f'"{status}"' in q and 'resume_when:' in q for q in scoped)


@pytest.mark.parametrize('failure', ['late-error', 'total-budget', 'cross-chunk-shadow'])
def test_split_candidates_refuse_whole_read_before_hydration(monkeypatch, failure):
    calls = []
    def query(proof, q, timeout):
        assert 'AS ?predicate' not in q, 'partial candidate set was hydrated'
        calls.append(q)
        if failure == 'late-error' and len(calls) == 6:
            raise ValueError('late branch timeout')
        row = dict(subject=S, graph=G)
        if failure == 'cross-chunk-shadow' and len(calls) == 2:
            row['graph'] = G + '#seeds-ephemeral'
        rows = [row] * (5000 if failure == 'total-budget' else 1)
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    with pytest.raises(PartialAnswer):
        seeds_plate.deferred_rows(PROOF).exact()
    assert len(calls) >= 2


def test_split_candidates_share_one_wall_budget(monkeypatch):
    clock = [0]
    monkeypatch.setattr(seeds_plate.time, 'monotonic', lambda: clock[0])
    calls = []
    def query(proof, q, timeout):
        calls.append(timeout)
        clock[0] = 31
        return dict(rows=[], count=0, truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    with pytest.raises(PartialAnswer, match='candidate time budget'):
        seeds_plate.deferred_rows(PROOF, timeout=30).exact()
    assert calls == [30]


def test_split_candidate_set_equals_union_on_real_graphs(monkeypatch):
    rdf = pytest.importorskip('rdflib', minversion='7.1')
    dataset = rdf.Dataset()
    expected = set()
    for graph in (G, G + '#seeds-ephemeral'):
        store = dataset.graph(rdf.URIRef(graph))
        cases = [('deferred', None, None),
                 ('open', seeds_plate.SCHEMA + 'scheduledTime', None),
                 ('open', seeds_plate.SEEDS + 'ontology/deferUntil', None)]
        cases += [(status, None, marker) for marker, statuses in (
            ('operator_quote:', ('open', 'blocked', 'in_progress')),
            ('resume_when:', ('open', 'blocked'))) for status in statuses]
        for i, (status, date, marker) in enumerate(cases):
            subject = rdf.URIRef(S + str(len(expected)))
            expected.add((str(subject), graph))
            store.add((subject, rdf.RDF.type, rdf.URIRef(seeds_plate.SCHEMA + 'Action')))
            store.add((subject, rdf.URIRef(seeds_plate.SEEDS + 'ontology/status'), rdf.Literal(status)))
            if date:
                store.add((subject, rdf.URIRef(date), rdf.Literal('2026-10-18')))
            if marker:
                store.add((subject, rdf.URIRef(seeds_plate.SEEDS + 'ontology/notes'), rdf.Literal(marker + ' yes')))
        # A closed note and a plain open row must not enter the candidate set.
        for status in ('closed', 'open'):
            subject = rdf.URIRef(S + status)
            store.add((subject, rdf.RDF.type, rdf.URIRef(seeds_plate.SCHEMA + 'Action')))
            store.add((subject, rdf.URIRef(seeds_plate.SEEDS + 'ontology/status'), rdf.Literal(status)))
            if status == 'closed':
                store.add((subject, rdf.URIRef(seeds_plate.SEEDS + 'ontology/notes'), rdf.Literal('operator_quote: no')))
    queries, found = [], set()
    def query(proof, q, timeout):
        if 'AS ?predicate' in q:
            raise ValueError('stop after complete candidate acquisition')
        queries.append(q)
        rows = [dict(subject=str(row.subject), graph=str(row.graph)) for row in dataset.query(q)]
        found.update((row['subject'], row['graph']) for row in rows)
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    with pytest.raises(PartialAnswer):
        seeds_plate.deferred_rows(PROOF, include_asks=True).exact()
    assert len(queries) == 12 and found == expected
    arms = [q.split(' WHERE { ', 1)[1].rsplit(' } LIMIT ', 1)[0] for q in queries]
    original = 'SELECT (STR(?s) AS ?subject) ?graph WHERE { ' + ' UNION '.join(arms) + ' } LIMIT 10000'
    union = {(str(row.subject), str(row.graph)) for row in dataset.query(original)}
    assert union == found == expected


def structural_fixture(monkeypatch, limit=4096, failure=None, *, accepted=None):
    """Native refusal shape/cost measured on 25x2x14 arms, without a server."""
    import io
    import json
    import re
    from urllib.error import HTTPError
    candidates = [dict(subject=seeds_plate.SEEDS + f'item/test-{i:03}', graph=G) for i in range(25)]
    calls = []
    def query(proof, text, timeout):
        if 'AS ?predicate' not in text:
            return dict(rows=candidates, count=len(candidates), truncated=False)
        identifiers = sorted(set(re.findall(r'<https://seeds.local/item/(test-\d+)>', text)))
        calls.append((identifiers, timeout))
        cost = (text.count(' UNION ') + 1) * 6 + 4
        if failure or cost > limit:
            status, message = failure or (400, f'SPARQL request is too deeply nested or too long a chain: structural cost {cost} exceeds the limit of {limit}. Split it into smaller requests.')
            raise HTTPError(PROOF.quipu_url + '/query', status, 'fixture refusal', {},
                            io.BytesIO(json.dumps({'error': message}).encode()))
        if accepted is not None:
            accepted.extend(identifiers)
        result = []
        for identifier in identifiers:
            for field in wire(id=identifier):
                result.append(dict(field, subject=seeds_plate.SEEDS + 'item/' + identifier))
        return dict(rows=result, count=len(result), truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    return calls


@pytest.mark.parametrize('limit', [4096, 600])
def test_structural_refusal_splits_until_all_25_candidates_are_evaluated(monkeypatch, tmp_path, limit):
    from shantytown.notify import DeferralAlerter
    accepted = []
    calls = structural_fixture(monkeypatch, limit, accepted=accepted)
    observation = seeds_plate.deferred_rows(PROOF)
    released = []
    rows = {row['id']: row for row in observation.exact()} if observation.complete else {}
    DeferralAlerter(tmp_path, None, None, read=observation.exact,
                    show=lambda ident: rows[ident], is_closed=lambda ident: True,
                    release=released.append, push=lambda *a: None).sweep()
    assert sorted(released) == [f'test-{i:03}' for i in range(25)]
    assert len(calls[0][0]) == seeds_plate.DEFERRED_FIELD_BATCH
    assert all(timeout > 0 for _, timeout in calls)
    assert len(calls) <= 49  # finite binary split tree, even if every leaf refuses
    assert sorted(accepted) == sorted(released)


def test_default_field_batch_fits_the_measured_structural_limit(monkeypatch):
    """aegis-6c4: the first attempt must not be a guaranteed refusal.

    Measured on Quipu 0.16.x: cost = 6 x UNION branches + 4, branches =
    subjects x 2 graphs x fields; 25 subjects with the real 20 fields cost 6004
    against 4096, so every first 25-subject read was a 400 then a halving.
    """
    fields = len(seeds_plate.FIELDS) + 1  # deferred_rows adds notes
    assert seeds_plate.DEFERRED_FIELD_BATCH * 2 * fields * 6 + 4 <= 4096
    # Same cost model as the native refusal, on the real field set: a full
    # board of 40 candidates is read with zero refusals.
    import io, json, re
    from urllib.error import HTTPError
    candidates = [dict(subject=seeds_plate.SEEDS + f'item/test-{i:03}', graph=G) for i in range(40)]
    refusals, reads = [], []
    def query(proof, text, timeout):
        if 'AS ?predicate' not in text:
            return dict(rows=candidates, count=len(candidates), truncated=False)
        cost = (text.count(' UNION ') + 1) * 6 + 4
        identifiers = sorted(set(re.findall(r'<https://seeds.local/item/(test-\d+)>', text)))
        if cost > 4096:
            refusals.append(cost)
            raise HTTPError(PROOF.quipu_url + '/query', 400, 'fixture refusal', {}, io.BytesIO(json.dumps({'error':
                f'SPARQL request is too deeply nested or too long a chain: structural cost {cost} exceeds the limit of 4096. Split it into smaller requests.'}).encode()))
        reads.append(identifiers)
        return dict(rows=[dict(field, subject=seeds_plate.SEEDS + 'item/' + i) for i in identifiers for field in wire(id=i)],
                    count=0, truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    rows = seeds_plate.deferred_rows(PROOF).exact()
    assert refusals == []
    assert sorted(r['id'] for r in rows) == [f'test-{i:03}' for i in range(40)]
    b = seeds_plate.DEFERRED_FIELD_BATCH
    assert [len(r) for r in reads] == [b] * (40 // b) + ([40 % b] if 40 % b else [])
    # New projected evidence can shrink the batch. Pin the measured boundary,
    # so both oversized requests and needlessly small batches fail this check.
    assert (b + 1) * 2 * fields * 6 + 4 > 4096


def test_single_candidate_structural_refusal_is_unknown_never_skipped(monkeypatch):
    calls = structural_fixture(monkeypatch, limit=1)
    result = seeds_plate.deferred_rows(PROOF)
    with pytest.raises(PartialAnswer, match='test-000.*UNKNOWN'):
        result.exact()
    assert not result.complete and result.at_least() == [] and len(calls[-1][0]) == 1
    assert len(calls) <= 6


@pytest.mark.parametrize('failure', [(400, 'malformed query'), (403, 'Forbidden'),
                                    (500, 'server error'), (400, 'structural cost refused')])
def test_other_http_refusals_never_split_or_hide_partial_read(monkeypatch, failure):
    calls = structural_fixture(monkeypatch, failure=failure)
    with pytest.raises(PartialAnswer):
        seeds_plate.deferred_rows(PROOF).exact()
    assert len(calls) == 1


def test_split_fields_share_original_batch_wall_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(seeds_plate.time, 'monotonic', lambda: clock[0])
    calls = structural_fixture(monkeypatch)
    original = seeds_plate._query
    def query(proof, text, timeout):
        try:
            return original(proof, text, timeout)
        finally:
            if 'AS ?predicate' in text:
                clock[0] = 31.0
    monkeypatch.setattr(seeds_plate, '_query', query)
    with pytest.raises(PartialAnswer, match='field time budget'):
        seeds_plate.deferred_rows(PROOF, timeout=30).exact()
    assert len(calls) == 1


def test_later_half_failure_never_returns_partial_candidates(monkeypatch):
    import io
    from urllib.error import HTTPError
    # Refuse the full batch, admit its left half, then fail the right half.
    # Derive the limit from the real projection: adding a governed field must
    # not cause extra splits that silently bypass the injected failure.
    batch = seeds_plate.DEFERRED_FIELD_BATCH
    half = batch // 2
    fields = len(seeds_plate.FIELDS) + 1  # deferred_rows adds notes
    limit = half * 2 * fields * 6 + 4
    expected = [batch, half, batch - half]
    calls = structural_fixture(monkeypatch, limit=limit)
    original = seeds_plate._query
    observed = []
    def query(proof, text, timeout):
        if 'AS ?predicate' in text:
            # Full batch refuses; left half completes; right half fails.
            import re
            ids = set(re.findall(r'<https://seeds.local/item/(test-\d+)>', text))
            observed.append(len(ids))
            if observed == expected:
                raise HTTPError(PROOF.quipu_url, 500, 'fixture failure', {}, io.BytesIO(b'{}'))
        return original(proof, text, timeout)
    monkeypatch.setattr(seeds_plate, '_query', query)
    result = seeds_plate.deferred_rows(PROOF)
    with pytest.raises(PartialAnswer):
        result.exact()
    assert not result.complete and result.at_least() == []
    assert observed == expected


def test_slow_success_still_respects_original_field_wall_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(seeds_plate.time, 'monotonic', lambda: clock[0])
    calls = structural_fixture(monkeypatch, limit=10000)
    original = seeds_plate._query
    def query(proof, text, timeout):
        result = original(proof, text, timeout)
        if 'AS ?predicate' in text:
            clock[0] = 31.0
        return result
    monkeypatch.setattr(seeds_plate, '_query', query)
    with pytest.raises(PartialAnswer, match='field time budget'):
        seeds_plate.deferred_rows(PROOF, timeout=30).exact()
    assert len(calls) == 1
