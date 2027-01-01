"""POST /verdict/verify is single-flight per host.

Four overlapping verifies from separate st processes recycled Quipu (#138):
each peaks at 0.7-1.4 GB server-side. These tests show the host lock saying
NO to a second concurrent request, a timed-out waiter failing closed, and an
identical in-flight verify in one process being answered once. Nothing on disk
ever stands in for Quipu's trust answer."""
from __future__ import annotations

import fcntl
import hashlib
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


class VerifyOverHttp(gv.Quipu):
    """The real Quipu.verify (and so the host lock) over a fake graph."""

    def __init__(self, fake):
        super().__init__("http://q.invalid")
        self.fake, self.posted = fake, []

    def query(self, sparql):
        return self.fake.query(sparql)

    def _post(self, path, body, headers):
        self.posted.append(path)
        return self.fake.verify(body)


def _spawn_approval(monkeypatch, tmp_path, quipu):
    from types import SimpleNamespace
    from shantytown import cli
    from test_gate_verdict import GRAPH, HEAD, NODE, PINNED
    monkeypatch.setattr(cli, "_spawn_verdict_policy",
                        lambda a: (SimpleNamespace(verdict_graph=GRAPH), None))
    monkeypatch.setattr(gv, "trusted_signers", lambda *a, **k: PINNED)
    monkeypatch.setattr(gv, "history", lambda *a, **k: [])
    return cli._spawn_verdict_approval(SimpleNamespace(root=tmp_path), "o/n", 5, NODE, HEAD,
                                       quipu=quipu)


def test_a_timed_out_verify_leaves_the_approval_unapproved(monkeypatch, tmp_path):
    pytest.importorskip("rdflib")
    from test_gate_verdict import GRAPH, SEED, SIGNER, FakeQuipu, _record
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    fake = FakeQuipu()
    fake.register(SIGNER, SEED)
    gv.write(_record(), quipu=fake, graph=GRAPH, seed=SEED, verifier=SIGNER)
    state = gv.verify_state_dir()
    monkeypatch.setattr(gv, "VERIFY_WAIT_S", 0.2)

    # Control: with the lock free the same record approves, so a "no" below is the lock's.
    free = VerifyOverHttp(fake)
    assert _spawn_approval(monkeypatch, tmp_path, free)["approved"] is True
    assert free.posted == ["/verdict/verify"]

    held_out = VerifyOverHttp(fake)
    state.mkdir(parents=True, exist_ok=True)
    with (state / "verdict-verify.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(gv.VerdictError, match="single-flight lock"):
            gv.approval(held_out, repo="o/n", pr=5, node_id=_record().pr_node,
                        head=_record().head, graph=GRAPH, signers=gv.trusted_signers())
        assert _spawn_approval(monkeypatch, tmp_path, held_out) is None
    assert held_out.posted == []


def test_a_planted_result_file_never_stands_in_for_quipu(tmp_path):
    # An earlier cut shared answers through this directory; a same-uid process
    # could plant a future-dated trusted answer there. It must be ignored.
    state = tmp_path / "s"
    payload = {"target_ref": "urn:gate:planted", "signature": "ab"}
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    planted = state / "verdict-verify.results"
    planted.mkdir(parents=True)
    (planted / key).write_text(json.dumps({"at": 9e18, "answer": {"trusted": True}}))
    calls = []
    answer = gv.single_flight_verify(payload, lambda: calls.append(1) or {"trusted": False},
                                     state=state)
    assert answer == {"trusted": False} and calls == [1]
    assert json.loads((state / "verdict-verify.jsonl").read_text())["outcome"] == "verified"


@pytest.fixture
def follower_waiting(monkeypatch):
    # A late second caller can get the right answer after a failed leader
    # without ever exercising the follower path.
    waiting = threading.Event()

    class ObservedFlight(gv._Flight):
        def __init__(self):
            super().__init__()
            wait = self.done.wait

            def observed_wait(timeout=None):
                waiting.set()
                return wait(timeout)

            self.done.wait = observed_wait

    monkeypatch.setattr(gv, "_Flight", ObservedFlight)
    return waiting


def test_identical_in_flight_verifies_coalesce(tmp_path, follower_waiting):
    state = tmp_path / "s"
    release, started, calls = threading.Event(), threading.Event(), []

    def slow():
        calls.append("first")
        started.set()
        assert release.wait(15)
        return {"trusted": True, "n": 1}

    def must_not_run():
        calls.append("second")
        return {"trusted": False}

    payload = {"target_ref": "urn:gate:same", "signature": "ab"}
    out = {}
    first = threading.Thread(target=lambda: out.setdefault(
        "a", gv.single_flight_verify(payload, slow, state=state, wait=5)))
    second = threading.Thread(target=lambda: out.setdefault(
        "b", gv.single_flight_verify(dict(payload), must_not_run, state=state, wait=5)))
    try:
        first.start()
        assert started.wait(5)
        second.start()
        assert follower_waiting.wait(5)
    finally:
        release.set()
        for thread in (first, second):
            if thread.ident is not None:
                thread.join(5)
        assert not first.is_alive()
        assert not second.is_alive()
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
    assert not (tmp_path / "s/verdict-verify.results").exists()
    assert not list((tmp_path / "s/verdict-verify.waiters").iterdir())


def test_a_follower_of_a_failed_verify_asks_quipu_itself(tmp_path, follower_waiting):
    state = tmp_path / "s"
    started, release, calls = threading.Event(), threading.Event(), []

    def boom():
        calls.append("leader")
        started.set()
        assert release.wait(15)
        raise gv.VerdictError("quipu /verdict/verify failed: boom")

    payload = {"target_ref": "urn:gate:fail", "signature": "cd"}
    out = {}

    def lead():
        try:
            gv.single_flight_verify(payload, boom, state=state, wait=5)
        except gv.VerdictError as exc:
            out["a"] = str(exc)

    first = threading.Thread(target=lead)
    second = threading.Thread(target=lambda: out.setdefault("b", gv.single_flight_verify(
        dict(payload), lambda: calls.append("follower") or {"trusted": False}, state=state, wait=5)))
    try:
        first.start()
        assert started.wait(5)
        second.start()
        assert follower_waiting.wait(5)
    finally:
        release.set()
        for thread in (first, second):
            if thread.ident is not None:
                thread.join(5)
        assert not first.is_alive()
        assert not second.is_alive()
    assert "boom" in out["a"] and out["b"] == {"trusted": False}
    assert calls == ["leader", "follower"]
