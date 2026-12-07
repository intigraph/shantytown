"""Finite HTTP observations shared by candidate scans in one tend pass."""
import json

import pytest

from shantytown.tend_read_reuse import read_scope, candidate_scan

from shantytown import seeds_plate, seeds_read_cache
from shantytown.sd import SdTracker
from test_seeds_read_cache import service  # noqa: F401


def test_candidate_sweep_transport_count(service, monkeypatch):  # noqa: F811
    proof, state = service
    proof.graph = 'urn:board'
    tracker = object.__new__(SdTracker)
    tracker.timeout = 5
    tracker.prove_store = lambda: proof
    tracker._use_remote_projection = lambda: True
    rows = [dict(id='work', status='open', priority=1, title='work')]
    from shantytown.answer import Answer
    monkeypatch.setattr(seeds_plate, 'owner_rows', lambda *a, **kw: Answer.complete_read(rows, how='finite owners'))
    monkeypatch.setattr(seeds_plate, 'ranking_rows', lambda *a, **kw: Answer.complete_read(rows, how='finite ranking'))
    # Disable the persistent accelerator: the count must measure this pass alone.
    monkeypatch.setenv('ST_SEEDS_READ_CACHE', '0')
    state['response'] = dict(rows=[dict(id='work', graph=proof.graph, evidence='eligible')],
                             count=1, truncated=False)
    def sweep():
        first = tracker.priority_rows()
        second = tracker.ranking_rows()
        return first, second, bool(first[0]) and bool(second[0])
    before = sweep()
    assert state['queries'] == 2
    with read_scope():
        after = sweep()
    assert json.dumps(after, sort_keys=True) == json.dumps(before, sort_keys=True)
    assert state['queries'] == 3  # two identical candidate reads now cost one POST
    with read_scope():
        sweep()
    assert state['queries'] == 4  # the next pass observes again


def test_request_identity_mutation_and_fresh_reads(service, monkeypatch):  # noqa: F811
    proof, state = service
    monkeypatch.setenv('ST_SEEDS_READ_CACHE', '0')
    with read_scope(), candidate_scan():
        for query in ('SELECT graph-one owner-one fields limit-1',
                      'SELECT graph-two owner-one fields limit-1',
                      'SELECT graph-one owner-two fields limit-1',
                      'SELECT graph-one owner-one other-fields limit-1',
                      'SELECT graph-one owner-one fields limit-2',
                      'SELECT graph-one owner-one defer-bound-2 limit-1'):
            seeds_plate._query(proof, query, 5)
        assert state['queries'] == 6
        seeds_plate._query(proof, query, 5)
        assert state['queries'] == 6
        monkeypatch.setenv('QUIPU_AGENT', 'other-reader')
        seeds_plate._query(proof, query, 5)
        assert state['queries'] == 7
        with seeds_read_cache.exact_reads():
            seeds_plate._query(proof, query, 5)
            seeds_plate._query(proof, query, 5)
        assert state['queries'] == 9
        seeds_read_cache.invalidate_stale()
        state['value'] = 'after'
        assert seeds_plate._query(proof, query, 5)['rows'][0]['value'] == 'after'
        assert state['queries'] == 10
    state['value'] = 'next pass'
    with read_scope(), candidate_scan():
        assert seeds_plate._query(proof, query, 5)['rows'][0]['value'] == 'next pass'
    assert state['queries'] == 11


@pytest.mark.parametrize('response', [dict(rows=[], count=0, truncated=True),
    dict(rows=[], count=1, truncated=False), dict(error='UNKNOWN')])
def test_incomplete_read_cannot_become_success(service, monkeypatch, response):  # noqa: F811
    proof, state = service
    monkeypatch.setenv('ST_SEEDS_READ_CACHE', '0')
    state['response'] = response
    with read_scope(), candidate_scan():
        for _ in range(2):
            with pytest.raises((ValueError, TypeError)):
                seeds_plate._query(proof, 'SELECT candidates', 5)
        assert state['queries'] == 2
        state['response'] = dict(rows=[], count=0, truncated=False)
        assert seeds_plate._query(proof, 'SELECT candidates', 5)['rows'] == []
        assert state['queries'] == 3


def test_http_error_and_caller_mutation_do_not_poison_reuse(service, monkeypatch):  # noqa: F811
    from urllib.error import HTTPError
    proof, state = service
    monkeypatch.setenv('ST_SEEDS_READ_CACHE', '0')
    with read_scope(), candidate_scan():
        value = seeds_plate._query(proof, 'SELECT candidates', 5)
        value['rows'].clear()
        assert seeds_plate._query(proof, 'SELECT candidates', 5)['rows']
        state['fail_query'] = True
        with pytest.raises(HTTPError):
            seeds_plate._query(proof, 'SELECT different candidates', 5)
        with pytest.raises(HTTPError):
            seeds_plate._query(proof, 'SELECT candidates', 5)
    assert state['queries'] == 3


def test_store_timeout_and_scan_scope_are_independent(service, monkeypatch):  # noqa: F811
    proof, state = service
    monkeypatch.setenv('ST_SEEDS_READ_CACHE', '0')
    with read_scope():
        # Ordinary reads and final observations never enter candidate reuse.
        seeds_plate._query(proof, 'SELECT candidates', 5)
        seeds_plate._query(proof, 'SELECT candidates', 5)
        with candidate_scan():
            seeds_plate._query(proof, 'SELECT candidates', 5)
            seeds_plate._query(proof, 'SELECT candidates', 4)
            proof.graph = 'urn:other-board'
            seeds_plate._query(proof, 'SELECT candidates', 4)
    assert state['queries'] == 5


def test_reuse_is_finite_and_invalidated_during_fetch():
    from shantytown import tend_read_reuse as reuse
    from types import SimpleNamespace
    proof = SimpleNamespace(graph='urn:board', quipu_url='http://example.invalid')
    with read_scope(), candidate_scan():
        for n in range(65):
            reuse.query(proof, str(n), 1, lambda: {'rows': []})
        assert len(reuse._SCOPE.get()['entries']) == 64
        assert reuse._SCOPE.get()['bytes'] <= 1024 * 1024
        reuse.invalidate()
        reuse.query(proof, 'large', 1, lambda: {'payload': 'x' * 1024 * 1024})
        assert reuse._SCOPE.get()['entries'] == {}
        def fetch():
            reuse.invalidate()
            return {'rows': []}
        reuse.query(proof, 'overlapping write', 1, fetch)
        assert reuse._SCOPE.get()['entries'] == {}
    assert reuse._SCOPE.get() is None
