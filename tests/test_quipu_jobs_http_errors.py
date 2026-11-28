"""HTTP diagnostics must preserve uncertain writes without leaking credentials."""
import io
from types import SimpleNamespace
import urllib.error

import pytest

from shantytown import quipu_auth, quipu_jobs as q


def operation(monkeypatch, write):
    client = q.JobCatalogue('urn:example:jobs', server='http://127.0.0.1:1')
    if not write:
        return client._fetch
    monkeypatch.setattr(client, '_fetch', lambda: dict(rows=[], count=0, truncated=False))
    monkeypatch.setattr(quipu_auth, 'write_headers',
                        lambda server: {'Authorization': 'Bearer fixture-secret'})
    decl = SimpleNamespace(job=SimpleNamespace(iri='urn:example:new'), turtle='')
    return lambda: client.declare(decl)


@pytest.mark.parametrize('write', [False, True])
def test_http_status_and_json_body_are_reported(monkeypatch, write):
    run = operation(monkeypatch, write)
    def fail(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 400, 'Bad Request',
                                     {'X-Private': 'never-print-header'},
                                     io.BytesIO(b'{"error":"owner shape missing"}'))
    monkeypatch.setattr(q.urllib.request, 'urlopen', fail)
    with pytest.raises(q.JobsUnavailable) as caught:
        run()
    message = str(caught.value)
    assert 'HTTP 400' in message and 'owner shape missing' in message
    assert 'never-print-header' not in message
    if write:
        assert 'outcome unknown' in message and 'read back before retrying' in message


@pytest.mark.parametrize('write', [False, True])
def test_error_body_read_is_bounded_and_terminal_safe(monkeypatch, write):
    run = operation(monkeypatch, write)
    class Bounded(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 1025
            return super().read(size)
    body = Bounded(b'why\xff\n\x1b[31m\r' + b'x' * 2000 + b'HIDDEN-TAIL')
    monkeypatch.setattr(q.urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.HTTPError('http://127.0.0.1:1', 503, 'unavailable', {}, body)))
    with pytest.raises(q.JobsUnavailable) as caught:
        run()
    message = str(caught.value)
    assert 'HTTP 503' in message and 'why\ufffd' in message and 'truncated' in message
    assert len(message) < 1400
    assert '\x1b' not in message and '\n' not in message and '\r' not in message
    assert 'HIDDEN-TAIL' not in message


def test_write_error_does_not_echo_bearer_from_server_body(monkeypatch):
    run = operation(monkeypatch, True)
    body = io.BytesIO(b'echo Authorization: Bearer fixture-secret')
    monkeypatch.setattr(q.urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.HTTPError('http://127.0.0.1:1', 400, 'bad', {}, body)))
    with pytest.raises(q.JobsUnavailable) as caught:
        run()
    assert 'fixture-secret' not in str(caught.value)
    assert '[redacted]' in str(caught.value)


@pytest.mark.parametrize('write', [False, True])
@pytest.mark.parametrize('error', [urllib.error.URLError('offline'), OSError('socket closed')])
def test_transport_error_semantics_are_unchanged(monkeypatch, write, error):
    run = operation(monkeypatch, write)
    def fail(*a, **k):
        raise error
    monkeypatch.setattr(q.urllib.request, 'urlopen', fail)
    with pytest.raises(q.JobsUnavailable) as caught:
        run()
    if write:
        assert str(error) in str(caught.value)
        assert 'outcome unknown' in str(caught.value)
    else:
        assert str(caught.value) == 'could not read declared job graph'


@pytest.mark.parametrize('write', [False, True])
def test_http_error_body_read_failure_keeps_status_and_semantics(monkeypatch, write):
    run = operation(monkeypatch, write)
    class Broken(io.BytesIO):
        def read(self, size):
            raise OSError('private response detail')
    monkeypatch.setattr(q.urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.HTTPError('http://127.0.0.1:1', 502, 'bad', {}, Broken())))
    with pytest.raises(q.JobsUnavailable) as caught:
        run()
    assert 'HTTP 502: response body unavailable' in str(caught.value)
    assert 'private response detail' not in str(caught.value)
    if write:
        assert 'outcome unknown' in str(caught.value)


def test_write_redacts_credential_cut_by_byte_bound(monkeypatch):
    run = operation(monkeypatch, True)
    body = io.BytesIO(b'x' * 1015 + b'fixture-secret' + b' trailing')
    monkeypatch.setattr(q.urllib.request, 'urlopen', lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.HTTPError('http://127.0.0.1:1', 400, 'bad', {}, body)))
    with pytest.raises(q.JobsUnavailable) as caught:
        run()
    assert 'fixture-' not in str(caught.value)
    assert '[redacted]' in str(caught.value)
