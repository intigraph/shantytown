"""Exercise the job lifecycle against a disposable released Shuttle broker."""
import json
import os
import shutil
import subprocess
import time

import pytest

from shantytown import cli, ephemeral as eph, job_broker, job_runs
from test_ephemeral import _st, store  # noqa: F401


@pytest.fixture
def broker(tmp_path, monkeypatch):
    binary = shutil.which("shuttle-signer")
    if not binary:
        pytest.skip("released shuttle-signer unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHUTTLE_SIGNER_SOCKET", "signer.sock")
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    monkeypatch.setenv("SHANTY_JOB_DEFINITIONS", "local")
    monkeypatch.delenv("SHUTTLE_ENTITY_NS", raising=False)
    proc = subprocess.Popen([binary, "serve", "--socket", "signer.sock",
                             "--admin-uid", str(os.getuid())],
                            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})
    try:
        for _ in range(100):
            assert proc.poll() is None
            try:
                assert job_broker._call("ping")["live"] == 0
                break
            except job_runs.RunRefused:
                time.sleep(.02)
        else:
            pytest.fail("test broker never came up")
        yield tmp_path
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def reserve(root, name="eph-task-abc123"):
    eph.write(root, dict(name=name, job="task", item="sample", spawned_by="launcher",
                         administrator="admin", state=eph.LAUNCHING, result=None,
                         deadline=time.time() + 300))
    return name


def test_spawn_through_report_and_teardown(broker, monkeypatch):
    name = reserve(broker)
    other = reserve(broker, "eph-task-def456")
    first = eph.run_begin(broker, name)
    assert first["error"] is None
    second = eph.run_begin(broker, other)
    assert first["registration"]["publicKey"] != second["registration"]["publicKey"]
    eph.mark_live(broker, name)
    rec = eph.read(broker, name)
    signer = job_runs.run_signer(broker, rec)
    token = json.loads(signer.path.read_text())
    assert signer.path.stat().st_mode & 0o777 == 0o600
    assert token not in json.dumps(rec)
    assert not (broker / ".config/shuttle/keys").exists()
    assert first["registration"] == dict(verifier=name, attests="urn:shuttle:run:" + name,
                                         job=name, item="sample", spawnedBy="launcher",
                                         publicKey=first["registration"]["publicKey"])
    with pytest.raises(job_runs.RunRefused, match="another run"):
        signer.advance(other, "work")
    assert signer.verify(name)
    # A stolen bearer cannot select the second identity even on the raw socket.
    event = job_broker._call("sign", token=token, step="work", agent=other,
                             run_iri="urn:shuttle:run:" + other)
    assert event["agent"] == name and event["run_iri"] == first["registration"]["attests"]
    assert eph.run_step(broker, other, "claim")["state"] == "claimed"
    monkeypatch.delenv("SHANTY_JOB_RUNS")
    assert eph.run_end(broker, other, "done")["state"] == "reported"
    finished = eph.read(broker, other)
    verifier = job_runs.run_signer(broker, finished)
    assert verifier.verify(other)
    finished["shuttle_run"]["signed"][0]["signature"] = "00" * 64
    with pytest.raises(job_runs.RunRefused, match="invalid broker signature"):
        verifier.verify(other)
    for job in (name, other):
        eph.teardown(broker, job, kill_session=lambda _: None)
        assert eph.read(broker, job)["shuttle_run"]["destroyed"]
    assert not signer.path.exists()
    with pytest.raises(job_runs.RunRefused, match="sign refused"):
        job_broker._call("sign", token=token, step="report")
    assert job_broker._call("ping")["live"] == 0


def test_registration_storage_failure_revokes_capability(broker, monkeypatch):
    name = reserve(broker)

    def fail(*args):
        raise OSError("storage unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(eph, "_store_run", fail)
        eph.run_begin(broker, name)
    assert "storage unavailable" in eph.read(broker, name)["shuttle_run"]["error"]
    assert job_broker._call("ping")["live"] == 0


def test_missing_broker_never_uses_a_crew_key(tmp_path, monkeypatch):
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    monkeypatch.setenv("SHUTTLE_SIGNER_SOCKET", str(tmp_path / "absent"))
    name = reserve(tmp_path)
    entry = eph.run_begin(tmp_path, name)
    assert entry["state"] is None and "broker create" in entry["error"]
    assert job_runs.signer_for(eph.read(tmp_path, name)) is None


@pytest.mark.parametrize("delivered", [True, False])
def test_cli_reaps_dead_pane_and_failed_launch(store, broker, delivered):
    root, panes, _ = store
    panes.behaviour["delivered"] = delivered
    with (root / "shantytown.toml").open("a") as config:
        config.write("lifetime_minutes = 15\n")
    status = _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1")
    (rec,) = eph.records(root)
    name = rec["name"]
    if delivered:
        assert status == cli.OK
        assert rec["shuttle_run"]["state"] == "claimed"
        assert job_runs.run_signer(root, rec).verify(name)
        panes.kill_session("st-" + name)
        _st(root, "--reap")
    else:
        assert status == cli.CANNOT_TELL
    ended = eph.read(root, name)
    assert ended["state"] == eph.DONE
    assert ended["shuttle_run"]["destroyed"]
    assert ended["shuttle_run"]["steps"] == (["claim", "fail"] if delivered else ["fail"])
    assert job_runs.run_signer(root, ended).verify(name)
    assert job_broker._call("ping")["live"] == 0
