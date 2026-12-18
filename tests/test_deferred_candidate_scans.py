"""aegis-zknv: one notes scan per (graph, status) selects the same candidates.

The deferral sweep's 16 sequential candidate SELECTs shared one 30 s deadline;
the ask and gate notes scans held ~27 of 28 s under load (probe 12-13 13:09Z).
Asks and gates now share one scan per (graph, status). These tests evaluate the
old 16 branches and the new ones with a real SPARQL engine over the same data
and require identical (subject, graph) sets, and bound the 429 retry."""
import json
from itertools import product
from urllib.error import HTTPError

import pytest
from rdflib import Dataset, Literal, URIRef
from rdflib.namespace import RDF

from shantytown import quipu_busy, seeds_plate
from shantytown.sd import StoreProof

SEEDS, SCHEMA = seeds_plate.SEEDS, seeds_plate.SCHEMA
G = 'https://example.test/graph'
GRAPHS = (G, G + '#seeds-ephemeral')
PROOF = StoreProof('--quipu', None, 'https://example.test', 'test', G)
NOTES = (None, '', 'repo: x', 'operator_quote: why', 'resume_when: closed:x',
         'operator_quote: a\nresume_when: closed:y', 'Operator_Quote: not a marker')
STATUSES = ('open', 'blocked', 'in_progress', 'deferred', 'closed')


def old_branches(graphs):
    """The branches as deferred_rows built them before aegis-zknv (frozen copy)."""
    iri = seeds_plate._iri
    branches = []
    for graph in graphs:
        branches.append(f'{{ GRAPH {iri(graph)} {{ ?s a <{SCHEMA}Action> ; '
                        f'<{SEEDS}ontology/status> "deferred" }} BIND({json.dumps(graph)} AS ?graph) }}')
        for predicate in (SCHEMA + 'scheduledTime', SEEDS + 'ontology/deferUntil'):
            branches.append(f'{{ GRAPH {iri(graph)} {{ ?s a <{SCHEMA}Action> ; '
                            f'<{SEEDS}ontology/status> "open" ; {iri(predicate)} ?date }} '
                            f'BIND({json.dumps(graph)} AS ?graph) }}')
    for graph in graphs:
        for status in ('open', 'blocked', 'in_progress'):
            branches.append(f'{{ GRAPH {iri(graph)} {{ ?s a <{SCHEMA}Action> ; '
                            f'<{SEEDS}ontology/status> {json.dumps(status)} ; '
                            f'<{SEEDS}ontology/notes> ?askNotes . '
                            'FILTER(CONTAINS(?askNotes, "operator_quote:")) } '
                            f'BIND({json.dumps(graph)} AS ?graph) }}')
    for graph in graphs:
        for status in ('open', 'blocked'):
            branches.append(f'{{ GRAPH {iri(graph)} {{ ?s a <{SCHEMA}Action> ; '
                            f'<{SEEDS}ontology/status> {json.dumps(status)} ; '
                            f'<{SEEDS}ontology/notes> ?gateNotes . '
                            'FILTER(CONTAINS(?gateNotes, "resume_when:")) } '
                            f'BIND({json.dumps(graph)} AS ?graph) }}')
    return branches


def dataset():
    """Every status x notes x dated combination, in both graphs."""
    data = Dataset()
    combos = product(GRAPHS, STATUSES, NOTES, (None, 'sched', 'defer'))
    for n, (graph, status, notes, dated) in enumerate(combos, 1):
        subject = URIRef(SEEDS + f'item/t-{n}')
        g = data.graph(URIRef(graph))
        g.add((subject, RDF.type, URIRef(SCHEMA + 'Action')))
        g.add((subject, URIRef(SEEDS + 'ontology/status'), Literal(status)))
        if notes is not None:
            g.add((subject, URIRef(SEEDS + 'ontology/notes'), Literal(notes)))
        if dated:
            predicate = SCHEMA + 'scheduledTime' if dated == 'sched' else SEEDS + 'ontology/deferUntil'
            g.add((subject, URIRef(predicate), Literal('2026-12-14T00:00:00Z')))
    return data


def run(data, query):
    return [{'subject': str(row.subject), 'graph': str(row.graph)} for row in data.query(query)]


def select(branch):
    return 'SELECT (STR(?s) AS ?subject) ?graph WHERE { ' + branch + ' } LIMIT 10000'


def new_candidates(monkeypatch, data, include_asks):
    """The candidate rows the current deferred_rows selects, executed by rdflib."""
    seen, queries = set(), []
    def query(proof, q, timeout):
        if 'AS ?predicate' in q:
            raise ValueError('stop after candidate selection')
        queries.append(q)
        rows = run(data, q)
        seen.update((r['subject'], r['graph']) for r in rows)
        return {'rows': rows, 'count': len(rows), 'truncated': False}
    monkeypatch.setattr(seeds_plate, '_query', query)
    seeds_plate.deferred_rows(PROOF, include_asks=include_asks)
    return seen, queries


def test_merged_scans_select_exactly_the_old_candidate_set(monkeypatch):
    data = dataset()
    old = {(r['subject'], r['graph']) for b in old_branches(GRAPHS) for r in run(data, select(b))}
    new, queries = new_candidates(monkeypatch, data, include_asks=True)
    assert new == old
    assert len(old) > 50                      # the fixture exercises every arm
    assert len(queries) == 12                 # 6 core + 6 notes scans, was 16
    assert sum('ontology/notes>' in q for q in queries) == 6


@pytest.mark.parametrize('status,marker,selected', [
    ('in_progress', 'resume_when: closed:x', False),  # gates never covered in_progress
    ('in_progress', 'operator_quote: why', True),
    ('blocked', 'resume_when: closed:x', True),
    ('closed', 'operator_quote: a\nresume_when: closed:y', False),
])
def test_marker_scope_per_status_is_unchanged(monkeypatch, status, marker, selected):
    data = Dataset()
    subject = URIRef(SEEDS + 'item/one')
    g = data.graph(URIRef(G))
    g.add((subject, RDF.type, URIRef(SCHEMA + 'Action')))
    g.add((subject, URIRef(SEEDS + 'ontology/status'), Literal(status)))
    g.add((subject, URIRef(SEEDS + 'ontology/notes'), Literal(marker)))
    new, _ = new_candidates(monkeypatch, data, include_asks=True)
    assert ((str(subject), G) in new) is selected


def test_without_asks_no_notes_scan(monkeypatch):
    _, queries = new_candidates(monkeypatch, dataset(), include_asks=False)
    assert len(queries) == 6 and not any('ontology/notes>' in q for q in queries)


def test_every_candidate_scan_binds_status_before_the_type_triple(monkeypatch):
    """Quipu joins in written order. A leading `?s a Action` walked every item
    before the status narrowed it: the six notes scans took 1.5-1.9 s each on
    the live board and status-first took about 0.1 s for the same subjects."""
    _, queries = new_candidates(monkeypatch, dataset(), include_asks=True)
    type_triple = f'?s a <{SCHEMA}Action>'
    for q in queries:
        status = q.index(f'<{SEEDS}ontology/status>')
        assert q.index(type_triple) > status, q
        if 'ontology/notes>' in q:
            assert q.index(type_triple) > q.index('FILTER('), q


def test_status_first_scans_still_require_the_action_type(monkeypatch):
    data = dataset()
    for graph in GRAPHS:
        g = data.graph(URIRef(graph))
        for n, status in enumerate(('deferred', 'open', 'blocked', 'in_progress')):
            untyped = URIRef(SEEDS + f'item/untyped-{n}')
            g.add((untyped, URIRef(SEEDS + 'ontology/status'), Literal(status)))
            g.add((untyped, URIRef(SEEDS + 'ontology/notes'), Literal('operator_quote: x')))
            g.add((untyped, URIRef(SCHEMA + 'scheduledTime'), Literal('2026-12-14T00:00:00Z')))
    old = {(r['subject'], r['graph']) for b in old_branches(GRAPHS) for r in run(data, select(b))}
    new, _ = new_candidates(monkeypatch, data, include_asks=True)
    assert new == old
    assert not any('untyped' in subject for subject, _ in new)


# --- 429: retried inside the existing deadline, never past it ---------------

def shed(code=429, retry_after=None):
    headers = {} if retry_after is None else {'Retry-After': str(retry_after)}
    return HTTPError('https://example.test/query', code, 'shed', headers, None)


@pytest.fixture
def clock(monkeypatch):
    now = {'t': 1000.0}
    monkeypatch.setattr(seeds_plate.time, 'monotonic', lambda: now['t'])
    monkeypatch.setattr(seeds_plate.time, 'sleep', lambda s: now.__setitem__('t', now['t'] + s))
    return now


def test_a_429_is_retried_after_the_busy_window(monkeypatch, clock):
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 2.0)
    answers = [shed(retry_after=1), {'rows': ['ok']}]  # the longer busy window wins
    calls = []
    def call(time_left):
        calls.append(time_left)
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    retries = {'left': 2}
    assert seeds_plate._shed_retry(call, clock['t'] + 30, retries, 'q') == {'rows': ['ok']}
    assert retries['left'] == 1
    assert calls[1] == pytest.approx(30 - 2.05)  # the wait came out of the same deadline


def test_a_long_retry_after_is_honoured_when_the_busy_file_is_unwritable(monkeypatch, clock):
    """apato-5: remaining() is 0 when the busy file cannot be written, but the
    429 says Retry-After: 60. With 30 s left the wait cannot fit: one call, no
    sleep, the 429 stands (UNKNOWN)."""
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 0.0)
    calls = []
    def call(time_left):
        calls.append(time_left)
        raise shed(retry_after=60)
    retries = {'left': 2}
    with pytest.raises(HTTPError):
        seeds_plate._shed_retry(call, clock['t'] + 30, retries, 'q')
    assert len(calls) == 1 and clock['t'] == 1000.0 and retries['left'] == 2


def test_a_short_retry_after_waits_its_own_length(monkeypatch, clock):
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 0.0)
    answers = [shed(retry_after=3), {'rows': []}]
    def call(time_left):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    assert seeds_plate._shed_retry(call, clock['t'] + 30, {'left': 2}, 'q') == {'rows': []}
    assert clock['t'] == pytest.approx(1003.05)


def test_a_busy_gate_refusal_is_retried_too(monkeypatch, clock):
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 1.0)
    answers = [quipu_busy.QuipuBusy('quipu busy'), {'rows': []}]
    def call(time_left):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    assert seeds_plate._shed_retry(call, clock['t'] + 30, {'left': 2}, 'q') == {'rows': []}


def test_a_429_that_does_not_fit_the_deadline_stands(monkeypatch, clock):
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 5.0)
    calls = []
    def call(time_left):
        calls.append(time_left)
        raise shed()
    with pytest.raises(HTTPError):
        seeds_plate._shed_retry(call, clock['t'] + 5.5, {'left': 2}, 'q')
    assert len(calls) == 1 and clock['t'] == 1000.0  # no sleep past the deadline


def test_retries_are_bounded_per_read(monkeypatch, clock):
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 0.5)
    calls = []
    def call(time_left):
        calls.append(time_left)
        raise shed()
    with pytest.raises(HTTPError):
        seeds_plate._shed_retry(call, clock['t'] + 30, {'left': 2}, 'q')
    assert len(calls) == 3


@pytest.mark.parametrize('code', [408, 500, 503])
def test_other_errors_are_not_retried(monkeypatch, clock, code):
    calls = []
    def call(time_left):
        calls.append(1)
        raise shed(code)
    with pytest.raises(HTTPError):
        seeds_plate._shed_retry(call, clock['t'] + 30, {'left': 2}, 'q')
    assert calls == [1]


def test_a_read_that_stays_shed_remains_unknown(monkeypatch):
    """End to end: a persistent 429 leaves the deferral read UNKNOWN, not empty."""
    monkeypatch.setattr(quipu_busy, 'remaining', lambda server: 0.0)
    monkeypatch.setattr(seeds_plate.time, 'sleep', lambda s: None)
    sent = []
    def query(proof, q, timeout):
        sent.append(q)
        raise shed()
    monkeypatch.setattr(seeds_plate, '_query', query)
    answer = seeds_plate.deferred_rows(PROOF, include_asks=True)
    from shantytown.answer import PartialAnswer
    with pytest.raises(PartialAnswer):
        answer.exact()
    assert 'HTTP Error 429' in (answer.caveat or '')
    assert len(sent) == 3                      # first send + the two bounded retries
