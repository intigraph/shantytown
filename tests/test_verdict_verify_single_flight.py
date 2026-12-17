"""POST /verdict/verify is single-flight per host.

Four overlapping verifies from separate st processes recycled Quipu (#138):
each peaks at 0.7-1.4 GB server-side. These tests show the host lock saying
NO to a second concurrent request, a timed-out waiter failing closed, and an
identical in-flight verify being answered once."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from shantytown import gate_verdict as gv

ROOT = Path(__file__).resolve().parents[1]


class StubVerify:
    """A /verdict/verify endpoint that measures how many requests overlap."""

    def __init__(self, delay: float = 0.3):
        self.delay, self.current, self.peak, self.calls = delay, 0, 0, 0
        self.guard = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with stub.guard:
                    stub.current += 1
                    stub.calls += 1
                    stub.peak = max(stub.peak, stub.current)
                time.sleep(stub.delay)
                with stub.guard:
                    stub.current -= 1
                body = json.dumps({"trusted": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    s = StubVerify()
    yield s
    s.close()


CHILD = """
import json, sys
from shantytown import gate_verdict as gv
answer = gv.Quipu(sys.argv[1]).verify({"target_ref": sys.argv[2], "signature": sys.argv[2]})
print(json.dumps(answer))
"""


def _verifiers(stub, tmp_path, targets):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SHANTY_", "ST_", "QUIPU_"))}
    env.update(XDG_STATE_HOME=str(tmp_path / "state"), PYTHONPATH=str(ROOT))
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, stub.url, t], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for t in targets]
    return [p.communicate(timeout=60) + (p.returncode,) for p in procs]


def test_four_concurrent_verifier_processes_never_overlap(stub, tmp_path):
    results = _verifiers(stub, tmp_path, [f"urn:gate:{i}" for i in range(4)])
    assert [r[2] for r in results] == [0, 0, 0, 0], results
    assert all(json.loads(r[0]) == {"trusted": True} for r in results)
    assert stub.calls == 4
    assert stub.peak == 1
    lines = [json.loads(x) for x in
             (tmp_path / "state/shantytown/verdict-verify.jsonl").read_text().splitlines()]
    assert len(lines) == 4 and {x["outcome"] for x in lines} == {"verified"}
    assert all({"waiters", "wait_ms"} <= set(x) for x in lines)
    # Overlap happened and was queued, not sent: a later process waited.
    assert max(x["wait_ms"] for x in lines) >= 200


def test_without_the_lock_the_stub_does_see_overlap(stub, tmp_path):
    # The fixture can fail: unserialised callers do overlap on the stub.
    q = gv.Quipu(stub.url)
    threads = [threading.Thread(target=q._post, args=("/verdict/verify", {}, {}))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert stub.peak > 1


def test_a_waiter_that_times_out_fails_closed(tmp_path):
    state = tmp_path / "s"
    state.mkdir()
    called = []
    with (state / "verdict-verify.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(gv.VerdictError, match="single-flight lock"):
            gv.single_flight_verify({"target_ref": "g"}, lambda: called.append(1) or {"trusted": True},
                                    state=state, wait=0.2)
    assert called == []
    line = json.loads((state / "verdict-verify.jsonl").read_text())
    assert line["outcome"] == "timeout" and line["wait_ms"] >= 200


def test_a_timed_out_verify_leaves_the_approval_unapproved(monkeypatch):
    # Through the real approval path the timeout is "not approved", never a pass.
    def refuse(payload, call, **kw):
        raise gv.VerdictError("quipu /verdict/verify not attempted: single-flight lock")
    monkeypatch.setattr(gv, "single_flight_verify", refuse)
    with pytest.raises(gv.VerdictError):
        gv.Quipu("http://q.invalid").verify({"target_ref": "g"})


def test_identical_in_flight_verifies_coalesce(tmp_path):
    state = tmp_path / "s"
    release, started, calls = threading.Event(), threading.Event(), []

    def slow():
        calls.append("first")
        started.set()
        release.wait(5)
        return {"trusted": True, "n": 1}

    def must_not_run():
        calls.append("second")
        return {"trusted": False}

    payload = {"target_ref": "urn:gate:same", "signature": "ab"}
    out = {}
    first = threading.Thread(target=lambda: out.setdefault(
        "a", gv.single_flight_verify(payload, slow, state=state, wait=5)))
    first.start()
    started.wait(5)
    second = threading.Thread(target=lambda: out.setdefault(
        "b", gv.single_flight_verify(dict(payload), must_not_run, state=state, wait=5)))
    second.start()
    time.sleep(0.1)
    release.set()
    first.join(5)
    second.join(5)
    assert out == {"a": {"trusted": True, "n": 1}, "b": {"trusted": True, "n": 1}}
    assert calls == ["first"]
    outcomes = [json.loads(x)["outcome"] for x in
                (state / "verdict-verify.jsonl").read_text().splitlines()]
    assert outcomes == ["verified", "coalesced"]


def test_a_different_or_later_verify_is_not_coalesced(tmp_path):
    state = tmp_path / "s"
    calls = []

    def call(tag):
        return lambda: calls.append(tag) or {"trusted": tag == "a"}

    p = {"target_ref": "urn:gate:x", "signature": "01"}
    assert gv.single_flight_verify(p, call("a"), state=state)["trusted"] is True
    # Same payload but after the answer was written: it is asked again.
    assert gv.single_flight_verify(p, call("b"), state=state)["trusted"] is False
    # A different signature on the same gate is a different question.
    gv.single_flight_verify({**p, "signature": "02"}, call("c"), state=state)
    assert calls == ["a", "b", "c"]


def test_a_failed_verify_is_not_shared_and_raises(tmp_path):
    def boom():
        raise gv.VerdictError("quipu /verdict/verify failed: boom")
    with pytest.raises(gv.VerdictError, match="boom"):
        gv.single_flight_verify({"target_ref": "g"}, boom, state=tmp_path / "s")
    assert not list((tmp_path / "s/verdict-verify.results").iterdir())
    assert not list((tmp_path / "s/verdict-verify.waiters").iterdir())
