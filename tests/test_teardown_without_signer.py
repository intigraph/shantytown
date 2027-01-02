"""A job ends without the optional signing package; a signed one is not waved through."""
import json
import sys
import time

import pytest

from shantytown import ephemeral as eph, job_broker, job_runs

NAME = "eph-task-abc123"


@pytest.fixture
def unsigned_host(tmp_path, monkeypatch):
    """No `cryptography`, and a `shuttle` on PATH that must never be asked."""
    assert job_broker  # loaded first, so that the undo restores this same module
    for name in [n for n in sys.modules if n.partition(".")[0] == "cryptography"] + ["cryptography"]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "shantytown.job_broker")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "shuttle").write_text(f"#!/bin/sh\necho asked >> '{tmp_path}/asked'\n")
    (tools / "shuttle").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    with pytest.raises(ImportError):
        from shantytown.job_broker import BrokerSigner  # noqa: F401
    root = tmp_path / "state"
    root.mkdir()
    yield root
    assert not (tmp_path / "asked").exists()


def reserve(root, name=NAME, **more):
    eph.write(root, dict(name=name, job="task", item="sample", spawned_by="launcher",
                         administrator="admin", state=eph.LIVE, result=None,
                         deadline=time.time() + 300, **more))


def capability(root, name=NAME):
    path = eph._path(root, name).with_name(f".{name}.cap")
    path.write_text(json.dumps({"token": "fixture", "run": name, "socket": "/absent"}))
    path.chmod(0o600)
    return path


def end(root):
    eph.teardown(root, NAME, kill_session=lambda _: None)
    return eph.read(root, NAME)


@pytest.mark.parametrize("entry", [
    {}, {"shuttle_run": {"state": None, "error": "no signer configured"}}])
def test_a_job_without_a_signed_run_reaches_done(unsigned_host, entry):
    reserve(unsigned_host, **entry)
    ended = end(unsigned_host)
    assert ended["state"] == eph.DONE
    assert ended.get("shuttle_run") == entry.get("shuttle_run")  # no invented failure


def test_required_signing_without_a_signer_refuses_and_still_ends(unsigned_host, monkeypatch):
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    reserve(unsigned_host, "eph-task-def456")
    assert eph.run_begin(unsigned_host, "eph-task-def456") is None
    refused = eph.read(unsigned_host, "eph-task-def456")["shuttle_run"]
    assert "cryptography" in refused["error"] and not refused.get("state")

    signed = {"registration": {"job": NAME}, "state": "claimed", "steps": ["claim"], "signed": [],
              "definition": job_runs.TASK["name"], "capability_hash": "0" * 64}
    reserve(unsigned_host, shuttle_run=signed)
    rec = eph.read(unsigned_host, NAME)
    rec["result"] = {"verdict": "done", "cause": "report", "summary": "fixture", "at": time.time()}
    eph.write(unsigned_host, rec)
    held = capability(unsigned_host)
    monkeypatch.setenv("SHANTY_JOB_RUNS", "shuttle")  # a later caller's setting lends no key
    ended = end(unsigned_host)
    assert ended["state"] == eph.DONE
    run = ended["shuttle_run"]
    assert (run["state"], run["steps"]) == ("claimed", ["claim"])
    assert run["error"].startswith("destroy failed") and "cryptography" in run["error"]
    assert "destroyed" not in run and held.exists()


def test_a_capability_without_a_ledger_entry_is_kept_and_named(unsigned_host):
    """Its starter was killed between the two writes; the file is the only record."""
    reserve(unsigned_host)
    held = capability(unsigned_host)
    ended = end(unsigned_host)
    assert ended["state"] == eph.DONE and held.exists()
    assert "cryptography" in ended["shuttle_run"]["error"]
    assert "destroyed" not in ended["shuttle_run"]
