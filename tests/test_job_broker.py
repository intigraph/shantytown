"""Exercise the job lifecycle against a disposable released Shuttle broker."""
import json
import os
import shutil
import subprocess
import time

import pytest

from shantytown import cli, ephemeral as eph, job_broker, job_runs
from test_ephemeral import _policy, _rec, _st, store  # noqa: F401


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
                             "--max-ttl", "21600", "--admin-uid", str(os.getuid())],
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
    token = json.loads(signer.path.read_text())["token"]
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


def test_teardown_recovers_create_before_ledger_commit(broker):
    name = reserve(broker)
    signer = job_runs.run_signer(broker, eph.read(broker, name))
    signer.start(job_runs.TASK, name)
    assert job_broker._call("ping")["live"] == 1
    eph.teardown(broker, name, kill_session=lambda _: None)
    assert job_broker._call("ping")["live"] == 0
    assert not signer.path.exists()
    assert eph.run_begin(broker, name) is None


def test_broker_reply_with_wrong_link_is_revoked(tmp_path, monkeypatch):
    name = reserve(tmp_path)
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    calls = []

    def call(op, **fields):
        calls.append(op)
        if op == "create":
            return dict(token="test-secret", agent=name, run_iri=fields["run_iri"],
                        public_key="ab" * 32, registration={"item": "wrong"})
        assert fields == {"token": "test-secret"}
        return {"destroyed": name}

    monkeypatch.setattr(job_broker, "_call", call)
    entry = eph.run_begin(tmp_path, name)
    assert calls == ["create", "destroy"]
    assert entry["state"] is None and "registration mismatch" in entry["error"]
    assert "test-secret" not in json.dumps(eph.read(tmp_path, name))


def test_replaced_token_or_socket_cannot_advance_another_run(broker, monkeypatch):
    name = reserve(broker)
    other = reserve(broker, "eph-task-def456")
    for job in (name, other):
        eph.run_begin(broker, job)
    signer = job_runs.run_signer(broker, eph.read(broker, name))
    second = job_runs.run_signer(broker, eph.read(broker, other))
    original = signer.path.read_bytes()
    signer.path.write_bytes(second.path.read_bytes())
    with pytest.raises(job_runs.RunRefused, match="run or broker socket changed"):
        signer.advance(name, "claim")
    signer.path.write_bytes(original)
    with monkeypatch.context() as patch:
        patch.setenv("SHUTTLE_SIGNER_SOCKET", "other.sock")
        with pytest.raises(job_runs.RunRefused, match="run or broker socket changed"):
            signer.advance(name, "claim")
    for job in (name, other):
        assert eph.run_step(broker, job, "claim")["state"] == "claimed"
        eph.teardown(broker, job, kill_session=lambda _: None)


@pytest.mark.parametrize("minutes,expected", [(15, 900), (360, 21600), (10080, 21600), (0, 21600)])
def test_broker_deadline(tmp_path, monkeypatch, minutes, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    rec = _rec(tmp_path, policy=_policy(lifetime_minutes=minutes))
    end = rec["spawned_at"] + expected
    assert rec["deadline"] == end
    assert eph.on_stop(tmp_path, rec["name"], None, end - 1) == ""
    assert eph.on_stop(tmp_path, rec["name"], None, end) == "timeout"
    ended = []
    eph.reap(tmp_path, pane_alive=lambda pane: True, end=lambda *args: ended.append(args), now=end)
    assert ended == [(rec["name"], "failed", "timeout")]


def test_create_refusal_never_extends_or_retries_with_a_crew_key(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    monkeypatch.setenv("SHANTY_JOB_DEFINITIONS", "local")
    rec = _rec(tmp_path, policy=_policy(lifetime_minutes=0), now=time.time())
    calls = []

    def refuse(op, **fields):
        calls.append((op, fields["expires_at"]))
        raise job_runs.RunRefused("broker create refused")

    monkeypatch.setattr(job_broker, "_call", refuse)
    monkeypatch.setattr(job_runs, "signer_for", lambda rec: pytest.fail("crew signer selected"))
    monkeypatch.setenv("SHANTY_JOB_BROKER_MAX_TTL", "86400")
    entry = eph.run_begin(tmp_path, rec["name"])
    assert entry["state"] is None and "broker create refused" in entry["error"]
    assert calls == [("create", rec["spawned_at"] + 21600)]
    assert eph.read(tmp_path, rec["name"])["deadline"] == rec["deadline"]


@pytest.mark.parametrize("maximum", ["", "0", "-1", "nan", "1.5", "1e3", "9" * 100])
def test_invalid_max_refuses_only_broker_jobs(tmp_path, monkeypatch, maximum):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHANTY_JOB_BROKER_MAX_TTL", maximum)
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    with pytest.raises(eph.Refused, match="SHANTY_JOB_BROKER_MAX_TTL"):
        _rec(tmp_path)
    assert not eph.records(tmp_path)
    monkeypatch.setenv("SHANTY_JOB_RUNS", "none")
    rec = _rec(tmp_path, policy=_policy(lifetime_minutes=0))
    assert rec["deadline"] == rec["spawned_at"] + 21600
    monkeypatch.setenv("SHANTY_JOB_RUNS", "shuttle")
    rec = _rec(tmp_path, policy=_policy(lifetime_minutes=10080))
    assert rec["deadline"] == rec["spawned_at"] + 21600


@pytest.mark.parametrize("repo_minutes,expected", [(1, 60), (10080, 601), (0, 601)])
def test_repo_override_precedes_broker_cap(tmp_path, monkeypatch, repo_minutes, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SHANTY_JOB_RUNS", "broker")
    monkeypatch.setenv("SHANTY_JOB_BROKER_MAX_TTL", "601")
    policy = _policy(limits={"task": {"lifetime_minutes": 2}},
                     repo_limits={"o/n": {"task": {"lifetime_minutes": repo_minutes}}})
    rec = _rec(tmp_path, repo="o/n", policy=policy)
    assert rec["deadline"] == rec["spawned_at"] + expected


def test_direct_and_queued_launch_share_deadline_with_signer(store, broker, monkeypatch):
    root, _, _ = store
    with (root / "shantytown.toml").open("a") as config:
        config.write("[ephemeral.limits.task]\nlifetime_minutes = 10080\n")
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda root: None)
    create = {}
    call = job_broker._call

    def capture(op, **fields):
        if op == "create":
            create[fields["job"]] = fields["expires_at"]
        return call(op, **fields)

    monkeypatch.setattr(job_broker, "_call", capture)
    for item in ("it-1", "it-2"):
        assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", item) == cli.OK
    assert len(eph.tickets(root)) == 1
    assert len(create) == 1
    for item, seconds in (("it-1", 21600), ("it-2", 601)):
        if item == "it-2":
            monkeypatch.setenv("SHANTY_JOB_BROKER_MAX_TTL", str(seconds))
            assert _st(root, "--drain") == cli.OK
        (rec,) = eph.live(root)
        name = rec["name"]
        assert rec["item"] == item
        assert create[name] == rec["deadline"] == rec["spawned_at"] + seconds
        assert rec["shuttle_run"]["state"] == "claimed"
        assert _st(root, "--stop", name) == cli.OK
        ended = eph.read(root, name)
        assert ended["shuttle_run"]["destroyed"]
        assert job_runs.run_signer(root, ended).verify(name)
        assert job_broker._call("ping")["live"] == 0
