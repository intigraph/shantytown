import http.client
import json
import urllib.parse

import pytest

from shantytown.watch_program import WatchRefused, WatchSpec, evaluate_watch
from shantytown import watch_sampler
from shantytown.watch_sampler import QuerySet, _http_fetch, _scalar, query_url, sample_at

DIGEST = 'a' * 64
BASE = 'http://prometheus.invalid:9090'


def spec(**overrides):
    value = {'version': 1, 'run_id': 'run-1', 'source_digest': DIGEST,
             'deployment_receipt': 'receipt-1', 'identity': 'deploy-abc',
             'start': 1000, 'window_seconds': 120, 'sample_seconds': 60,
             'maximum': {'error_rate': 0.05, 'p95_seconds': 3.0}}
    value.update(overrides)
    return WatchSpec.validate(value)


QUERIES = {'error_rate': 'sum(rate(errors_total[5m]))', 'p95_seconds': 'histogram_quantile(0.95, x)'}


def vector_at(value, stamp):
    return json.dumps({'status': 'success', 'data': {'resultType': 'vector',
                       'result': [{'metric': {}, 'value': [stamp, value]}]}}).encode()


def vector(value):
    """A good answer: stamped with whatever instant the request asked for."""
    return lambda at: vector_at(value, at)


def fake(answers):
    """answers: query -> bytes | Exception. Records the requested URLs."""
    seen = []

    def fetch(url, timeout):
        seen.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)['query'][0]
        at = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)['time'][0])
        answer = answers[query]
        if isinstance(answer, Exception):
            raise answer
        return answer(at) if callable(answer) else answer
    fetch.seen = seen
    return fetch


def test_two_good_scalars_make_a_complete_observation_that_passes():
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    rows = [sample_at(s, q, at, identity='deploy-abc', base_url=BASE,
                      fetch=fake({QUERIES['error_rate']: vector('0.01'), QUERIES['p95_seconds']: vector('1.5')}))
            for at in s.grid()]
    assert rows[0].metrics == {'error_rate': 0.01, 'p95_seconds': 1.5}
    assert evaluate_watch(s, rows, now=s.end, activation='ACTIVE').safety == 'PASS'


def test_a_bound_breach_is_reported_as_breach():
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    row = sample_at(s, q, 1000, identity='deploy-abc', base_url=BASE,
                    fetch=fake({QUERIES['error_rate']: vector('0.5'), QUERIES['p95_seconds']: vector('1')}))
    assert evaluate_watch(s, [row], now=1000, activation='ACTIVE').safety == 'BREACH'


@pytest.mark.parametrize('bad', [
    TimeoutError('slow'),
    OSError('refused'),
    b'not json',
    json.dumps({'status': 'error', 'error': 'bad query'}).encode(),
    json.dumps({'status': 'success', 'data': {'resultType': 'vector', 'result': []}}).encode(),
    json.dumps({'status': 'success', 'data': {'resultType': 'vector', 'result': [
        {'value': [1, '0']}, {'value': [1, '0']}]}}).encode(),
    vector('NaN'),
    vector('+Inf'),
    vector('-1'),
    vector_at('0.01', 999),          # a cached answer for another instant
    vector_at('0.01', '1000'),       # timestamp not numeric
    vector_at('0.01', True),
    json.dumps({'status': 'success', 'data': {'resultType': 'vector',
                'result': [{'value': ['0.01']}]}}).encode(),
    http.client.IncompleteRead(b'{"status"'),
    http.client.BadStatusLine('garbage'),
    json.dumps({'status': 'success', 'data': {'resultType': 'matrix', 'result': []}}).encode(),
])
def test_an_unreadable_metric_is_omitted_and_never_passes_as_zero(bad):
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    rows = [sample_at(s, q, at, identity='deploy-abc', base_url=BASE,
                      fetch=fake({QUERIES['error_rate']: bad, QUERIES['p95_seconds']: vector('1')}))
            for at in s.grid()]
    assert 'error_rate' not in rows[0].metrics
    result = evaluate_watch(s, rows, now=s.end, activation='ACTIVE')
    assert result.safety == 'UNKNOWN'
    assert 'metric coverage incomplete' in result.reasons


def test_scalar_result_type_is_accepted():
    body = json.dumps({'status': 'success', 'data': {'resultType': 'scalar', 'result': [1, '2.5']}}).encode()
    assert _scalar(body, 1) == 2.5
    assert _scalar(body, 2) is None


def test_the_query_is_asked_at_the_grid_instant():
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    fetch = fake({QUERIES['error_rate']: vector('0'), QUERIES['p95_seconds']: vector('0')})
    sample_at(s, q, 1060, identity='deploy-abc', base_url=BASE, fetch=fetch)
    times = {urllib.parse.parse_qs(urllib.parse.urlsplit(u).query)['time'][0] for u in fetch.seen}
    assert times == {'1060'}


def test_a_changed_deployment_identity_supersedes_the_run():
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    row = sample_at(s, q, 1000, identity='deploy-other', base_url=BASE,
                    fetch=fake({QUERIES['error_rate']: vector('0'), QUERIES['p95_seconds']: vector('0')}))
    assert evaluate_watch(s, [row], now=1000, activation='ACTIVE').safety == 'SUPERSEDED'


def test_query_map_must_name_exactly_the_limited_metrics():
    s = spec()
    with pytest.raises(WatchRefused):
        QuerySet.validate(s, {'error_rate': 'x'})
    with pytest.raises(WatchRefused):
        QuerySet.validate(s, dict(QUERIES, extra='y'))
    with pytest.raises(WatchRefused):
        QuerySet.validate(s, dict(QUERIES, error_rate=''))


def test_off_grid_time_and_bad_base_url_are_refused_not_unknown():
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    fetch = fake({})
    with pytest.raises(WatchRefused):
        sample_at(s, q, 1001, identity='deploy-abc', base_url=BASE, fetch=fetch)
    with pytest.raises(WatchRefused):
        sample_at(s, q, 1000, identity='deploy-abc', base_url='file:///etc/passwd', fetch=fetch)
    assert fetch.seen == []
    with pytest.raises(WatchRefused):
        query_url('http://h/x?y=1', 'up', 1000)


def test_a_cached_answer_repeated_across_the_grid_cannot_pass():
    """Review finding 1: the old fixture reused timestamp 1000 at 1060 and passed."""
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    stale = {QUERIES['error_rate']: vector_at('0.01', 1000), QUERIES['p95_seconds']: vector_at('1', 1000)}
    rows = [sample_at(s, q, at, identity='deploy-abc', base_url=BASE, fetch=fake(stale)) for at in s.grid()]
    assert rows[0].metrics and rows[1].metrics == {}
    assert evaluate_watch(s, rows, now=s.end, activation='ACTIVE').safety == 'UNKNOWN'


def test_a_broken_http_exchange_omits_only_that_metric():
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    row = sample_at(s, q, 1000, identity='deploy-abc', base_url=BASE,
                    fetch=fake({QUERIES['error_rate']: http.client.IncompleteRead(b'x'),
                                QUERIES['p95_seconds']: vector('1')}))
    assert row.metrics == {'p95_seconds': 1.0}


class Trickle:
    """A response that hands out one byte per read while the clock advances."""
    def __init__(self, clock, body, step):
        self.clock, self.body, self.step = clock, body, step

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read1(self, n):
        self.clock.now += self.step
        chunk, self.body = self.body[:1], self.body[1:]
        return chunk


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_a_trickling_body_is_abandoned_at_the_whole_request_deadline():
    """Review finding 2: socket timeouts alone let a slow body run forever."""
    clock = Clock()
    body = vector_at('0.01', 1000)
    opener = lambda url, timeout: Trickle(clock, body, step=0.5)
    with pytest.raises(TimeoutError):
        _http_fetch('http://h/x', 5.0, opener=opener, clock=clock)
    assert clock.now <= 5.5


def test_a_prompt_body_is_read_whole_within_the_deadline():
    clock = Clock()
    body = vector_at('0.01', 1000)
    opener = lambda url, timeout: Trickle(clock, body, step=0.0)
    assert _http_fetch('http://h/x', 5.0, opener=opener, clock=clock) == body


class Bulk(Trickle):
    def read1(self, n):
        chunk, self.body = self.body[:n], self.body[n:]
        return chunk


def test_an_oversized_body_is_refused():
    clock = Clock()
    big = b'x' * (watch_sampler.MAX_RESPONSE_BYTES + 1)
    with pytest.raises(ValueError):
        _http_fetch('http://h/x', 5.0, opener=lambda u, timeout: Bulk(clock, big, 0.0), clock=clock)


def test_live_sampling_and_offline_replay_reach_the_same_verdict():
    """Review finding 4: the same captured window through sample_at + evaluate_watch
    and through watch_replay gives the same verdict, for a pass, a breach and a gap."""
    from dataclasses import asdict
    from shantytown.watch_replay import replay
    s = spec()
    q = QuerySet.validate(s, QUERIES)
    windows = {
        'PASS': {1000: ('0.01', '1'), 1060: ('0.02', '1.2'), 1120: ('0.01', '0.9')},
        'BREACH': {1000: ('0.01', '1'), 1060: ('0.30', '1.2'), 1120: ('0.01', '0.9')},
        'UNKNOWN': {1000: ('0.01', '1'), 1060: (None, '1.2'), 1120: ('0.01', '0.9')},
    }
    for expected, capture in windows.items():
        def fetch(url, timeout, capture=capture):
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            at = int(params['time'][0])
            value = capture[at][0 if params['query'][0] == QUERIES['error_rate'] else 1]
            if value is None:
                raise TimeoutError('gap')
            return vector_at(value, at)
        rows = [sample_at(s, q, at, identity='deploy-abc', base_url=BASE, fetch=fetch) for at in s.grid()]
        live = evaluate_watch(s, rows, now=s.end, activation='ACTIVE')
        offline = replay(s, {'version': 1, 'run_id': s.run_id, 'source_digest': s.source_digest,
                             'deployment_receipt': s.deployment_receipt, 'now': s.end,
                             'activation': 'ACTIVE', 'samples': [asdict(r) for r in rows]})
        assert live.safety == offline['result']['safety'] == expected
        assert asdict(live) == offline['result']
