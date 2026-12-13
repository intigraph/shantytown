import json
import urllib.parse

import pytest

from shantytown.watch_program import WatchRefused, WatchSpec, evaluate_watch
from shantytown.watch_sampler import QuerySet, _scalar, query_url, sample_at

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


def vector(value):
    return json.dumps({'status': 'success', 'data': {'resultType': 'vector',
                       'result': [{'metric': {}, 'value': [1000, value]}]}}).encode()


def fake(answers):
    """answers: query -> bytes | Exception. Records the requested URLs."""
    seen = []

    def fetch(url, timeout):
        seen.append(url)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)['query'][0]
        answer = answers[query]
        if isinstance(answer, Exception):
            raise answer
        return answer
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
    assert _scalar(body) == 2.5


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
