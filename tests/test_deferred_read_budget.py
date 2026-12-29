"""The deferral candidate read keeps ONE deadline and says where it went.

A 30 s deferral read measured 34.7 s: candidate selection had its own deadline,
then field projection and certification each started a fresh allowance. A pass
that timed out logged only "time budget reached", so the sweep went blind
(tracker-store) without naming the phase. These tests pin the shared deadline,
the phase trace, and that a healthy pass after a blind one clears tracker-store
through the real backend path without releasing anything early."""
import json
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError

import pytest

from shantytown import feed_check, quipu_busy, seeds_plate, seeds_read_cache
from shantytown.answer import PartialAnswer
from shantytown.sd import StoreProof

G = 'https://example.test/graph'
PROOF = StoreProof('--quipu', None, 'https://example.test', 'test', G)
NOW = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
CANDIDATE_QUERIES = 12  # deferred/dated (6) + one notes scan per graph and status (6)


def subject(identifier):
    return seeds_plate.SEEDS + 'item/' + identifier


def wire(identifier, **overrides):
    row = dict(id=identifier, title='held', status='deferred', priority=1,
               created_at='2026-10-01T00:00:00Z', assignee='dearing')
    row.update(overrides)
    fields = {**seeds_plate.FIELDS, seeds_plate.SEEDS + 'ontology/notes': 'notes'}
    inverse = {v: k for k, v in fields.items()}
    return [dict(subject=subject(identifier), graph=G, predicate=inverse[k], value=v)
            for k, v in row.items() if v is not None]


@pytest.fixture
def clock(monkeypatch):
    now = {'t': 0.0}
    monkeypatch.setattr(seeds_plate.time, 'monotonic', lambda: now['t'])
    return now


def fixture(monkeypatch, clock, *, select=0.0, project=0.0, seen=None):
    """Candidate queries each spend `select` seconds; the field query `project`."""
    seen = seen if seen is not None else []
    def query(proof, text, timeout):
        if 'AS ?predicate' in text:
            seen.append(('project', timeout))
            clock['t'] += project
            return dict(rows=wire('test-one'), count=1, truncated=False)
        seen.append(('select', timeout))
        clock['t'] += select
        return dict(rows=[dict(subject=subject('test-one'), graph=G)], count=1, truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    return seen


def test_projection_gets_only_what_selection_left(monkeypatch, clock):
    seen = fixture(monkeypatch, clock, select=2.0)
    answer = seeds_plate.deferred_rows(PROOF, timeout=30, include_asks=True)
    assert [row['id'] for row in answer.exact()] == ['test-one']
    projected = [timeout for phase, timeout in seen if phase == 'project']
    assert len(seen) == CANDIDATE_QUERIES + 1
    assert projected == [pytest.approx(30 - 2.0 * CANDIDATE_QUERIES)]
    assert 'select=24.00s/12q project=0.00s/1b certify=0.00s budget=30s' in answer.how


def test_a_slow_selection_cannot_buy_projection_a_fresh_budget(monkeypatch, clock):
    """Old shape: 29.99 s of selection then a fresh 30 s for fields, so a 31 s
    projection still succeeded and the read took 61 s of a 30 s budget."""
    seen = fixture(monkeypatch, clock, select=29.99 / CANDIDATE_QUERIES, project=1.01)
    answer = seeds_plate.deferred_rows(PROOF, timeout=30, include_asks=True)
    with pytest.raises(PartialAnswer, match='field time budget'):
        answer.exact()
    assert answer.at_least() == []
    assert seen[-1][0] == 'project' and seen[-1][1] == pytest.approx(0.01)
    assert '[failed in project; select=29.99s/12q project=1.01s/1b certify=- budget=30s]' in answer.caveat


def test_certification_gets_only_what_is_left(monkeypatch, clock):
    fixture(monkeypatch, clock, select=10.0 / CANDIDATE_QUERIES, project=15.0)
    certified = []
    def certify(server, graphs, entities, membership, timeout, opener):
        certified.append(timeout)
        clock['t'] += 6.0
        raise ValueError('projection change-feed time budget reached')
    monkeypatch.setattr(seeds_read_cache, 'certify_projection', certify)
    answer = seeds_plate.deferred_rows(PROOF, timeout=30, include_asks=True)
    with pytest.raises(PartialAnswer):
        answer.exact()
    assert certified == [pytest.approx(5.0)]
    assert 'failed in certify; select=10.00s/12q project=15.00s/1b certify=6.00s' in answer.caveat


def test_the_trace_names_selection_when_selection_fails(monkeypatch, clock):
    def query(proof, text, timeout):
        clock['t'] += 31.0
        return dict(rows=[], count=0, truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)
    answer = seeds_plate.deferred_rows(PROOF, timeout=30, include_asks=True)
    with pytest.raises(PartialAnswer, match='candidate time budget'):
        answer.exact()
    assert '[failed in select; select=31.00s/1q project=-/0b certify=- budget=30s]' in answer.caveat


# --- the sweep: blind, then healthy -----------------------------------------

class _Reg:
    def get(self, name):
        raise LookupError(name)

    def all(self):
        return []


class _Panes:
    def exists(self, pane):
        return False


def _iso(delta):
    return (NOW + delta).isoformat().replace('+00:00', 'Z')


def test_a_healthy_pass_after_a_blind_one_clears_tracker_store_without_early_release(
        tmp_path, monkeypatch):
    """Failed then healthy, through the backend's real deferred_rows: the blind
    passes keep every retry count and release nothing; the first complete read
    drops tracker-store, releases only the lapsed item, and logs its timings."""
    from shantytown.notify import DeferralAlerter
    store = {
        'test-lapsed': dict(id='test-lapsed', title='held', status='deferred', priority=1,
                            created_at='2026-10-01T00:00:00Z', assignee='dearing',
                            defer_until=_iso(timedelta(days=-1))),
        'test-future': dict(id='test-future', title='held', status='deferred', priority=1,
                            created_at='2026-10-01T00:00:00Z', assignee='dearing',
                            defer_until=_iso(timedelta(days=3))),
    }
    shed = {'on': True}
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setenv('QUIPU_PRIORITY', 'background')
    now = [1000.0]
    monkeypatch.setattr(quipu_busy.time, 'time', lambda: now[0])
    attempts, sleeps = [], []
    monkeypatch.setattr(seeds_plate.time, 'sleep', sleeps.append)

    def query(proof, text, timeout):
        quipu_busy.gate(proof.quipu_url)
        attempts.append(text)
        if shed['on']:
            error = HTTPError(proof.quipu_url, 429, 'shed', {'Retry-After': '2'}, None)
            quipu_busy.observe(proof.quipu_url, error)
            raise error
        if 'AS ?predicate' in text:
            rows = [field for row in store.values()
                    for field in wire(row['id'], **{k: v for k, v in row.items() if k != 'id'})]
        else:
            rows = [dict(subject=subject(identifier), graph=G) for identifier in store]
        return dict(rows=rows, count=len(rows), truncated=False)
    monkeypatch.setattr(seeds_plate, '_query', query)

    class Backend:
        def backstop_rows(self):
            return seeds_plate.deferred_rows(PROOF, timeout=30, include_asks=True)
    monkeypatch.setattr(feed_check, 'backend_adapter', lambda root, reg: Backend())

    releases, sent, logs = [], [], []
    def release(identifier):
        releases.append(identifier)
        store[identifier].update(status='open', defer_until=None, assignee=None)
    alerter = DeferralAlerter(tmp_path, _Reg(), _Panes(), log=logs.append,
                              push=lambda _r, _p, text: sent.append(text) or 'admin',
                              show=lambda identifier: dict(store[identifier]),
                              release=release, now=lambda: NOW)
    retries = tmp_path / 'notify' / 'deferral-retries.json'
    retries.parent.mkdir(parents=True)
    retries.write_text(json.dumps({'test-other': 2}))  # an unrelated pending failure

    for _ in range(2):
        alerter.sweep()
    assert len(attempts) == 1
    assert sleeps == []
    assert releases == [] and sent == []
    counts = json.loads(retries.read_text())
    assert counts == {'test-other': 2, 'tracker-store': 2}
    blind = [line for line in logs if 'could not read the store' in line]
    assert len(blind) == 2 and all('failed in select' in line for line in blind)

    assert 'quipu busy' in blind[1]
    now[0] += 2
    shed['on'] = False
    alerter.sweep()
    assert releases == ['test-lapsed']
    assert store['test-future']['status'] == 'deferred'
    assert 'tracker-store' not in json.loads(retries.read_text())
    healthy = [line for line in logs if 'store read complete' in line]
    assert healthy and 'candidates=2' in healthy[-1] and 'select=' in healthy[-1]
    assert not any('tracker-store' in text for text in sent)

    # Cleared, not merely paused: two more blind passes stay below the limit.
    shed['on'] = True
    for _ in range(2):
        alerter.sweep()
    assert not any('tracker-store' in text for text in sent)
    assert releases == ['test-lapsed']
