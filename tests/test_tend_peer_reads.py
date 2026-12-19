"""A peer without stall recipients must not repeatedly list the board."""
import json
import os
import socket
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import action_handoffs, ephemeral, feed_check, notify
from shantytown.answer import Answer
from shantytown.protocols import Agent
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes


def test_peer_stall_reads_follow_roster(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", {"HOME": str(tmp_path)})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("network"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("child"))
    monkeypatch.setattr(ephemeral, "live", lambda root: [])
    calls = []
    url = "http://fixture.invalid"

    def run(cmd, **kw):
        assert kw["env"]["HOME"] == str(tmp_path)
        assert cmd[:3] == ["sd", "--quipu", url]
        calls.append(cmd[3])
        # A store without a native named graph uses the SDK listing path.
        proof = dict(location_source="--quipu", quipu_url=url, prefix="board", graph=None)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(proof if cmd[3] == "where" else []), "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(feed_check, "_br_tracker", lambda *a: SdTracker(
        repo=str(tmp_path), quipu=url, prefix="board"))
    agents = []
    reg = SimpleNamespace(all=lambda: Answer.complete_read(agents, how="fixture"))
    panes = NullPanes()
    worker = notify.StalledAlerter(tmp_path, reg, panes, None)
    lead = notify.LeadStallAlerter(tmp_path, reg, panes, None)
    lead._save({"former": {}, "away": {"since": 1}})

    def sweep():
        worker.sweep(agents)
        lead.sweep(agents)

    agents.extend([Agent("away", role="lead"), Agent("worker")])
    for _ in range(2):
        sweep()
    assert calls == []
    assert lead._load() == {"away": {"since": 1}}
    agents[:] = [Agent("worker", pane="w"), Agent("lead", role="lead", pane="l")]
    for _ in range(2):
        calls.clear()
        sweep()
        assert [verb for verb in calls if verb != "where"] == ["list", "list", "ready"]


def test_empty_peer_preserves_receipt_read_barrier(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    def unavailable():
        raise TimeoutError("active read failed")

    def sweep():
        return action_handoffs.tend_sweep(tmp_path, [], None, None, object(),
                                          unavailable, lambda: pytest.fail("mail"))

    assert sweep() == []
    with action_handoffs.Handoffs(tmp_path).state() as data:
        data["digest"] = {"lead": {"pending": {"body": "existing"}}}
    with pytest.raises(TimeoutError):
        sweep()
    with action_handoffs.Handoffs(tmp_path).state() as data:
        assert data["digest"]["lead"]["pending"]["body"] == "existing"
