"""A job's Shuttle run exports with ONE start time and passes the real `shuttle verify`.

Measured 2026-12-18: `shuttle verify` on a real ephemeral job run refused with
"needs exactly one exported start time". The run was in the local Shuttle
log, signed, with one start, but Quipu held none of it. The drain on that
host had stopped at a start record from before Shuttle signed starts, so no
later run was exported. The tests in test_job_runs.py checked signatures
against the local log, which is why they stayed green while the exported
record was empty.

These tests take the path a consumer takes: st's signer records the run, the
unmodified `shuttle export` drains it over HTTP, and the unmodified `shuttle
verify` re-checks it from the graph alone. The graph is tests.offline_quipu
on 127.0.0.1, so no test touches a deployment or the crew's keys.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

from shantytown import job_runs as jr
from tests.offline_quipu import OfflineQuipu

pytestmark = pytest.mark.skipif(shutil.which("shuttle") is None,
                                reason="shuttle CLI not installed")

IDENTITY = "urn:shuttle:graph:identity"


def _shuttle(*args, check=False):
    return subprocess.run(["shuttle", *args], capture_output=True, text=True,
                          timeout=60, check=check)


def _registration(agent: str) -> str:
    """`shuttle keys init` prints the turtle a human loads; take it verbatim."""
    out = _shuttle("keys", "init", agent, "--workflow", "*", check=True).stdout
    return out[out.index("@prefix"):]


@pytest.fixture
def quipu(tmp_path, monkeypatch):
    monkeypatch.setenv("SHUTTLE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SHUTTLE_KEY_DIR", str(tmp_path / "keys"))   # never the crew's keys
    monkeypatch.delenv("QUIPU_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("QUIPU_AUTH_TOKEN_FILE", str(tmp_path / "no-token"))
    with OfflineQuipu() as q:
        monkeypatch.setenv("QUIPU_SERVER", q.url)
        yield q


def _job_run(name="eph-task-abc123"):
    """One job, recorded the way spawn, claim and report record it."""
    s = jr.RegisteredKeySigner(identity="admin", binary=shutil.which("shuttle"))
    rec = {"name": name, "job": "task", "administrator": "admin", "item": "x-1"}
    rec["shuttle_run"] = jr.begin(rec, s)
    assert rec["shuttle_run"]["error"] is None
    jr.step(rec, "claim", s)
    assert jr.end(rec, "done", s)["state"] == "reported"
    return rec


def test_an_exported_job_run_verifies_from_the_graph(quipu):
    quipu.load(IDENTITY, _registration("admin"))
    rec = _job_run()
    exported = _shuttle("export")
    assert exported.returncode == 0, exported.stderr
    result = _shuttle("verify", rec["name"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all 3 exported transitions verify; signed start verifies" in result.stdout


def test_a_run_that_was_never_exported_does_not_verify(quipu):
    """The failure seen on the real run: recorded locally, absent from the graph."""
    quipu.load(IDENTITY, _registration("admin"))
    rec = _job_run()
    result = _shuttle("verify", rec["name"])
    assert result.returncode != 0
    assert "needs exactly one exported start time" in result.stderr


def test_an_exported_run_signed_by_an_unregistered_key_fails(quipu):
    """The check can say no: the identity graph holds a different admin key."""
    _registration("admin")              # the signer's own key exists, but is not loaded
    rec = _job_run()
    assert _shuttle("export").returncode == 0
    other = _registration("someone-else").replace('"someone-else"', '"admin"')
    quipu.load(IDENTITY, other)
    result = _shuttle("verify", rec["name"])
    assert result.returncode == 1
    assert "BAD OR UNREGISTERED START SIGNATURE" in result.stdout
    assert "4 signature(s) FAILED verification" in result.stdout
