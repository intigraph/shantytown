"""Bounded retry of rate-limited forge reads.

A rate-limiting proxy in front of the forge answered one 429 to a branch read
during PR preflight, and the whole end-of-job publication failed with it.
"""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
import io
import urllib.error

import pytest

from shantytown import pr_preflight
from shantytown.pr_preflight import ForgejoAPI, ForgejoError

PATH = 'repos/example/project/branches/wt%2Fjob'


class Response:
    headers = {}

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, *args): return b'{"name": "wt/job"}'


def http_error(code, headers=None):
    return urllib.error.HTTPError('http://forge.example/api/v1/' + PATH, code, 'limited',
                                  headers or {}, io.BytesIO(b''))


@pytest.fixture
def forge(monkeypatch, tmp_path):
    token = tmp_path / 'token'
    token.write_text('synthetic-secret-token\n')
    token.chmod(0o600)
    answers, requests, sleeps = [], [], []
    clock = [0.0]

    def open_request(request, **kwargs):
        requests.append(request.method)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(pr_preflight.urllib.request, 'build_opener',
                        lambda *a: SimpleNamespace(open=open_request))
    monkeypatch.setattr(pr_preflight, '_sleep', sleep)
    monkeypatch.setattr(pr_preflight, '_clock', lambda: clock[0])
    monkeypatch.setattr(pr_preflight, '_jitter', lambda: 0.5)
    api = ForgejoAPI('forge.example', environ={'SHANTY_FORGE_TOKEN_FILE': str(token)})
    return SimpleNamespace(api=api, answers=answers, requests=requests, sleeps=sleeps)


def test_get_429_then_200_succeeds(forge, capsys):
    forge.answers[:] = [http_error(429), Response()]
    assert forge.api(PATH) == {'name': 'wt/job'}
    assert forge.requests == ['GET', 'GET']
    assert len(forge.sleeps) == 1
    log = capsys.readouterr().err
    assert log.count('\n') == 1
    assert 'forge GET ' + PATH + ': HTTP 429; retry 2/4 in' in log
    assert 'synthetic-secret-token' not in log


def test_503_on_head_is_retried(forge):
    forge.answers[:] = [http_error(503), Response()]
    forge.api(PATH, method='HEAD')
    assert forge.requests == ['HEAD', 'HEAD']


def test_retry_after_seconds_honoured(forge):
    forge.answers[:] = [http_error(429, {'Retry-After': '3'}), Response()]
    forge.api(PATH)
    assert forge.sleeps == [3.0]


def test_retry_after_capped(forge):
    forge.answers[:] = [http_error(429, {'Retry-After': '3600'}), Response()]
    forge.api(PATH)
    assert forge.sleeps == [pr_preflight._RETRY_AFTER_CAP]


def test_retry_after_http_date_honoured():
    now = datetime(2026, 12, 25, 4, 7, 0, tzinfo=timezone.utc)
    later = format_datetime(now + timedelta(seconds=7), usegmt=True)
    assert pr_preflight._retry_after({'Retry-After': later}, now=now) == 7.0
    past = format_datetime(now - timedelta(seconds=7), usegmt=True)
    assert pr_preflight._retry_after({'Retry-After': past}, now=now) == 0.0
    assert pr_preflight._retry_after({'Retry-After': 'soon'}, now=now) is None


def test_backoff_grows_without_retry_after(forge):
    forge.answers[:] = [http_error(429), http_error(429), http_error(429), Response()]
    forge.api(PATH)
    assert forge.sleeps == [0.5, 1.0, 2.0]


@pytest.mark.parametrize('method', ['POST', 'PATCH', 'DELETE', 'PUT'])
def test_write_429_not_retried(forge, method):
    forge.answers[:] = [http_error(429), Response()]
    with pytest.raises(ForgejoError) as caught:
        forge.api(PATH, {'title': 'x'}, method=method)
    assert forge.requests == [method]
    assert forge.sleeps == []
    assert caught.value.status == 429
    assert caught.value.stderr == 'forge request rejected'


def test_other_errors_not_retried(forge):
    forge.answers[:] = [http_error(404), Response()]
    with pytest.raises(ForgejoError) as caught:
        forge.api(PATH)
    assert caught.value.status == 404
    assert forge.requests == ['GET']


def test_attempt_budget_exhausted_names_rate_limit(forge):
    forge.answers[:] = [http_error(429) for _ in range(10)]
    with pytest.raises(ForgejoError) as caught:
        forge.api(PATH)
    assert forge.requests == ['GET'] * pr_preflight._RETRY_ATTEMPTS
    assert caught.value.status == 429
    assert caught.value.stderr == 'rate limited (429) after 4 attempts'
    assert 'rate limited (429) after 4 attempts' in str(caught.value.detail())


def test_time_budget_exhausted_stops_early(forge, monkeypatch):
    monkeypatch.setattr(pr_preflight, '_RETRY_TOTAL_CAP', 15.0)
    forge.answers[:] = [http_error(429, {'Retry-After': '10'}) for _ in range(10)]
    with pytest.raises(ForgejoError) as caught:
        forge.api(PATH)
    # A second 10s wait would pass the 15s total, so it gives up after two.
    assert forge.sleeps == [10.0]
    assert caught.value.stderr == 'rate limited (429) after 2 attempts'


def test_503_budget_exhausted_names_unavailable(forge):
    forge.answers[:] = [http_error(503) for _ in range(10)]
    with pytest.raises(ForgejoError) as caught:
        forge.api(PATH)
    assert caught.value.stderr == 'unavailable (503) after 4 attempts'
