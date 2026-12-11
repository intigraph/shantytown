"""Store-read counts across distinct stop invocations, including negative controls."""
import pytest

from shantytown import haul_snapshot, seeds_plate, seeds_read_cache
from shantytown.answer import Answer
from shantytown.sd import SdTracker
from test_seeds_read_cache import service  # noqa: F401


def test_unchanged_stops_reuse_fields_but_check_gates(service, monkeypatch):
    proof, state = service
    proof.graph = 'urn:test:board'
    fields, gates = [], []
    def project(*args, **kwargs):
        fields.append(1)
        with seeds_read_cache.direct_reads():
            seeds_plate._query(proof, 'SELECT fixture-active-fields', 2)
        return Answer.complete_read([dict(id='held', status='in_progress', revision=state['tx'])],
                                    how='fixture')
    monkeypatch.setattr(seeds_plate, 'owner_rows', project)
    def readiness(rows, proof):
        gates.append(1)
        with seeds_read_cache.direct_reads():
            seeds_plate._query(proof, 'SELECT fixture-readiness', 2)
        return {'held'}
    def stop():
        tracker = SdTracker(quipu=proof.quipu_url, prefix='test')
        tracker.prove_store = lambda: proof
        tracker._use_remote_projection = lambda: True
        tracker._candidate_ready = readiness
        tracker._tend_order = lambda rows: rows
        return tracker
    monkeypatch.setenv('ST_SEEDS_READ_CACHE', '0')
    for _ in range(3):
        tracker = stop()
        assert tracker.haul_active_rows('worker').exact()[0]['revision'] == 10
    assert len(fields) == len(gates) == 3 and state['watermarks'] == 0
    assert state['queries'] == 6
    state['queries'] = 0
    fields.clear()
    gates.clear()
    monkeypatch.delenv('ST_SEEDS_READ_CACHE')
    for _ in range(3):
        tracker = stop()
        assert tracker.haul_active_rows('worker').exact()[0]['revision'] == 10
    assert len(fields) == 1 and len(gates) == 3
    assert state['watermarks'] == 4  # before/after miss, one per hit
    assert state['queries'] == 4  # one field read plus three readiness reads
    state['tx'] += 1
    assert tracker.haul_active_rows('worker').exact()[0]['revision'] == 11
    assert len(fields) == 2 and len(gates) == 4


@pytest.mark.parametrize('change', ['graph', 'owner', 'store', 'config', 'expiry'])
def test_changed_identity_or_expiry_refreshes(service, monkeypatch, change):
    proof, state = service
    proof.graph = 'urn:test:board'
    fields = []
    def fetch():
        fields.append(1)
        return [dict(id='held', status='in_progress', revision=1)]
    clock = [1000.0]
    monkeypatch.setattr(haul_snapshot.cache.time, 'time', lambda: clock[0])
    haul_snapshot.read(proof, 'worker', 2, fetch)
    owner = 'worker'
    if change == 'graph':
        proof.graph += ':other'
    elif change == 'owner':
        owner = 'other'
    elif change == 'store':
        state['store'] = 'replaced'
    elif change == 'config':
        monkeypatch.setenv('ST_OPS_RECORD_EXCLUSION', '0')
    else:
        clock[0] += 61
    haul_snapshot.read(proof, owner, 2, fetch)
    assert len(fields) == 2


def test_unreadable_watermark_never_serves_old_fields(service):
    proof, state = service
    proof.graph = 'urn:test:board'
    haul_snapshot.read(proof, 'worker', 2, lambda: [])
    state['fail_mark'] = True
    with pytest.raises(Exception):
        haul_snapshot.read(proof, 'worker', 2, lambda: pytest.fail('recovery enumeration'))


def test_failed_refresh_is_not_cached_empty(service):
    proof, state = service
    proof.graph = 'urn:test:board'
    state['tx'] += 1
    def fail():
        raise RuntimeError('projection UNKNOWN')
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        haul_snapshot.read(proof, 'worker', 2, fail)
    assert haul_snapshot.read(proof, 'worker', 2, lambda: [dict(
        id='positive', status='in_progress', revision=1)])[0]['id'] == 'positive'


def test_moving_read_is_not_published(service):
    proof, state = service
    proof.graph = 'urn:test:board'
    def moving():
        state['tx'] += 1
        return []
    with pytest.raises(RuntimeError, match='watermark moved'):
        haul_snapshot.read(proof, 'worker', 2, moving)
    assert haul_snapshot.read(proof, 'worker', 2, lambda: [dict(
        id='positive', status='in_progress', revision=1)])[0]['id'] == 'positive'


def test_readiness_change_is_observed_on_cached_fields(service, monkeypatch):
    proof, state = service
    proof.graph = 'urn:test:board'
    calls = []
    def project(*args, **kwargs):
        calls.append(1)
        return Answer.complete_read([dict(id='held', status='in_progress', revision=1)],
                                    how='fixture')
    monkeypatch.setattr(seeds_plate, 'owner_rows', project)
    tracker = SdTracker(quipu=proof.quipu_url, prefix='test')
    tracker.prove_store = lambda: proof
    tracker._use_remote_projection = lambda: True
    allowed = {'held'}
    tracker._candidate_ready = lambda rows, proof: allowed
    tracker._tend_order = lambda rows: rows
    assert len(tracker.haul_active_rows('worker').exact()) == 1
    allowed.clear()
    assert tracker.haul_active_rows('worker').exact() == []
    assert len(calls) == 1
