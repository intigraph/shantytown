"""Write refusals retain bounded diagnostics and leave capture statements owed."""
import io
import urllib.error

import pytest

from shantytown import operator_capture as oc, quipu, quipu_auth


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(quipu_auth, "write_headers", lambda server: {
        "Authorization": "Bearer fixture-secret"})
    return quipu.QuipuRegistry(server="https://fixture.invalid")


def fail_with(monkeypatch, code, body):
    def fail(req, timeout):
        raise urllib.error.HTTPError(req.full_url, code, "private reason", {}, body)
    monkeypatch.setattr(quipu.urllib.request, "urlopen", fail)


@pytest.mark.parametrize("method", ["_knot", "_retract"])
@pytest.mark.parametrize("code", [400, 403, 422, 500, 503])
def test_http_classification_and_reason(client, monkeypatch, method, code):
    fail_with(monkeypatch, code, io.BytesIO(
        b'{"error":"No loaded shape sanctions OperatorMessage"}'))
    expected = quipu.QuipuWriteRejected if code < 500 else quipu.QuipuUnreachable
    args = ("fixture",) if method == "_knot" else ("subject", "predicate", "object")
    with pytest.raises(expected) as caught:
        getattr(client, method)(*args)
    assert f"HTTP {code}" in str(caught.value)
    assert "No loaded shape sanctions OperatorMessage" in str(caught.value)
    assert "fixture.invalid" not in str(caught.value)


def test_flush_retains_refusal_and_owed_statement(client, monkeypatch, tmp_path):
    record = oc.capture(tmp_path, "words", recipient="worker", session="session",
                        channel="inbox", writer=lambda *args: (_ for _ in ()).throw(OSError()))
    fail_with(monkeypatch, 400, io.BytesIO(
        b'{"error":"unknown rdf:type https://private.invalid/ontology/OperatorMessage; '
        b'Authorization: Bearer fixture-secret\\n\\u001b[31m"}'))
    done, failures = oc.flush(tmp_path, writer=lambda r, s: client._knot(oc.turtle(client.onto, r, s)))
    assert done == 0 and len(failures) == 1
    message = failures[0]
    assert "QuipuWriteRejected" in message and "HTTP 400" in message
    assert "OperatorMessage" in message
    assert "private.invalid" not in message and "fixture-secret" not in message
    assert "https://" not in message and "\x1b" not in message and "\n" not in message
    assert oc.load(tmp_path, record.key).owed() == ["message"]


def test_bounded_body_and_credential_fragment(client, monkeypatch):
    class Bounded(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 1025
            return super().read(size)
    fail_with(monkeypatch, 400, Bounded(b"x" * 1015 + b"fixture-secret" + b"HIDDEN"))
    with pytest.raises(quipu.QuipuWriteRejected) as caught:
        client._knot("fixture")
    assert len(str(caught.value)) < 1100
    assert "fixture-" not in str(caught.value) and "HIDDEN" not in str(caught.value)


def test_broken_error_body(client, monkeypatch):
    class Broken(io.BytesIO):
        def read(self, size):
            raise OSError("private body failure")
    fail_with(monkeypatch, 400, Broken())
    with pytest.raises(quipu.QuipuWriteRejected, match="HTTP 400: response body unavailable"):
        client._knot("fixture")
