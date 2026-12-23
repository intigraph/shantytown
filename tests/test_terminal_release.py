"""An operator frees a retained job's slot; its evidence and outcome never change."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import cli, config, ephemeral as eph, recruit, terminal_release as tr
from shantytown import terminal_verification as tv
from test_terminal_verification import ended, plan, root, teardown  # noqa: F401


def retained(root, monkeypatch, state="flagged"):
    """A really ended job the controller refused to dispose, with its workspace."""
    name = ended(root)
    tree = root / "trees" / name
    tree.mkdir(parents=True)
    (tree / "proof.json").write_text("{}")
    rec = eph.read(root, name)
    rec.update(workspace=str(tree), worktree_of=str(root))
    eph.write(root, rec)
    monkeypatch.setattr(tv, "_invoke", lambda *_: state)
    with pytest.raises(eph.Refused, match="evidence retained"):
        teardown(root, name)
    return name


def release(root, name, **kw):
    if "proof" not in kw:
        kw["proof"] = tr.proof_of(eph.read(root, name))
    args = dict(actor="boss", reason="kept for review",
                session_exists=lambda _: False, in_use=lambda _: False, now=1500.0)
    return tr.release(root, name, **{**args, **kw})


def policy(cap=1):
    return config.Ephemeral(max_agents=cap)


def held(root):
    return bool(eph.cap_refusal(root, policy(), "claude", "task"))


@pytest.mark.parametrize("state", sorted(tr.RETAINED))
def test_release_frees_only_the_slot(root, monkeypatch, state):
    name = retained(root, monkeypatch, state)
    before = eph.read(root, name)
    assert held(root) and recruit.free_slots(root, policy()) == 0
    saved, proof, created = release(root, name)
    assert created and not held(root) and recruit.free_slots(root, policy()) == 1
    audit = saved["terminal_release"]
    assert audit == dict(proof=proof, actor="boss", reason="kept for review", at=1500.0,
                         verification=state, evidence=[before["workspace"]])
    assert {k: v for k, v in saved.items() if k != "terminal_release"} == before
    assert not tv.finalized(saved) and saved["state"] == eph.ENDING
    assert Path(before["workspace"], "proof.json").exists()
    # Still live for its item: no second job starts on it by accident.
    assert eph.task_holders(root, "sample-1") == [f"{name} (ending)"]
    assert any("slot released by boss" in line for line in eph.render([saved], 1600))


def test_every_capacity_count_agrees(root, monkeypatch):
    name = retained(root, monkeypatch)
    ticket = dict(id="q-1", state=eph.QUEUED, job="task", harness="claude", item="x", enqueued_at=1)
    def counts():
        live = eph.live(root)
        return (len(eph.route([ticket], live, cap=1, harness_caps={}, shares={})),
                eph.harness_rooms(policy(), live, [])[live[0]["harness"]],
                recruit.harness_room(root, policy(), live[0]["harness"]),
                "0/1 slot(s)" in eph.pool_status(root, policy(), 1, 1500)[0])
    assert counts() == (0, 0, 0, False)
    release(root, name)
    assert counts() == (1, 1, 1, True)


def test_reap_and_teardown_never_touch_a_released_job(root, monkeypatch):
    name = retained(root, monkeypatch, "unknown")
    release(root, name)
    before = eph.read(root, name)
    # The verifier would now pass, which must not dispose of released evidence.
    monkeypatch.setattr(tv, "_invoke", lambda *_: pytest.fail("checked again"))
    monkeypatch.setattr(eph, "_teardown_io", lambda *a, **kw: pytest.fail("disposed"))
    eph.reap(root, now=1e9, pane_alive=lambda _: False, end=lambda *_: pytest.fail("ended"))
    with pytest.raises(eph.Refused, match="released by an operator"):
        eph.teardown(root, name, kill_session=lambda _: pytest.fail("killed"),
                     session_exists=lambda _: False)
    assert eph.read(root, name) == before
    assert Path(before["workspace"], "proof.json").exists()


@pytest.mark.parametrize("change,match", [
    (dict(proof=None), "does not match"), (dict(proof="0" * 64), "does not match"),
    (dict(actor=None), "named actor"), (dict(actor=" "), "named actor"),
    (dict(reason=None), "--reason"), (dict(reason=" "), "--reason"),
    (dict(reason="x" * 2001), "--reason"),
    (dict(session_exists=None), "termination unproven"),
    (dict(session_exists=lambda _: True), "termination unproven"),
    (dict(session_exists=lambda _: None), "termination unproven"),
    (dict(in_use=lambda _: True), "in use"), (dict(in_use=lambda _: None), "in use")])
def test_unproven_requests_keep_the_slot(root, monkeypatch, change, match):
    name = retained(root, monkeypatch)
    before = eph.read(root, name)
    with pytest.raises(eph.Refused, match=match):
        release(root, name, **change)
    assert eph.read(root, name) == before and held(root)


def test_missing_workspace_or_receipt_keeps_the_slot(root, monkeypatch):
    name = retained(root, monkeypatch)
    rec = eph.read(root, name)
    proof = tr.proof_of(rec)
    Path(rec["workspace"]).rename(root / "moved")
    with pytest.raises(eph.Refused, match="missing"):
        release(root, name)
    (root / "moved").rename(rec["workspace"])
    for field, value in (("terminal_verification", None), ("terminal_reconciliation", None),
                         ("result", None), ("deadline", 1199)):
        eph.write(root, dict(rec, **{field: value}))
        with pytest.raises(eph.Refused, match="no recorded check"):
            release(root, name, proof=proof)
        assert held(root)


@pytest.mark.parametrize("fields", [
    dict(state="live"), dict(state="launching"), dict(state="done"),
    dict(uid_binding={}), dict(mini={"port": 1})])
def test_active_done_and_protected_jobs_refuse(root, monkeypatch, fields):
    name = retained(root, monkeypatch)
    proof = tr.proof_of(eph.read(root, name))
    eph.write(root, dict(eph.read(root, name), **fields))
    with pytest.raises(eph.Refused, match="not an ending job|protected UID or mini"):
        release(root, name, proof=proof)
    assert "terminal_release" not in eph.read(root, name)


def test_verified_unscoped_and_unknown_jobs_refuse(root, monkeypatch):
    name = retained(root, monkeypatch)
    rec = eph.read(root, name)
    rec["terminal_verification"]["state"] = "verified"
    eph.write(root, rec)
    with pytest.raises(eph.Refused, match="ordinary teardown"):
        release(root, name, proof="x")
    other = plan(root, "sample-10")
    eph.write(root, dict(other, state="ending"))
    with pytest.raises(eph.Refused, match="not an ending job"):
        release(root, other["name"], proof="x")
    with pytest.raises(eph.Refused, match="no ephemeral job"):
        release(root, "eph-task-ffffff", proof="x")
    with pytest.raises(eph.Refused, match="exact ephemeral job name"):
        release(root, "../boss", proof="x")


def test_replay_is_idempotent_and_conflicts_refuse(root, monkeypatch):
    name = retained(root, monkeypatch)
    first, proof, _ = release(root, name)
    again, _, created = release(root, name, now=9999.0)
    assert not created and again == first
    for change in (dict(actor="other"), dict(reason="another"), dict(proof="0" * 64)):
        with pytest.raises(eph.Refused):
            release(root, name, **change)
    assert eph.read(root, name) == first


def test_interrupted_write_frees_nothing_and_retries(root, monkeypatch):
    name = retained(root, monkeypatch)
    before = eph.read(root, name)
    with monkeypatch.context() as patch:
        patch.setattr(eph.os, "replace", lambda *a, **kw: (_ for _ in ()).throw(OSError("cut")))
        with pytest.raises(OSError, match="cut"):
            release(root, name)
    assert eph.read(root, name) == before and held(root)
    assert release(root, name)[2] and not held(root)


def test_retained_worktree_is_locked_against_other_sweepers(root, monkeypatch):
    import subprocess
    name = retained(root, monkeypatch)
    rec = eph.read(root, name)
    main, tree = root / "main", root / "linked"

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-C", str(main), *args], capture_output=True, text=True)
    main.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"],
                 ["worktree", "add", "-q", str(tree)]):
        assert git(*args).returncode == 0
    eph.write(root, dict(rec, workspace=str(tree)))
    with monkeypatch.context() as patch:
        patch.setattr("shantytown.event_cleanup.git",
                      lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
        with pytest.raises(eph.Refused, match="could not be locked"):
            release(root, name)
    assert held(root)
    # Interrupted after the lock: the slot stays held and the retry completes.
    with monkeypatch.context() as patch:
        patch.setattr(eph.os, "replace", lambda *a, **kw: (_ for _ in ()).throw(OSError("cut")))
        with pytest.raises(OSError, match="cut"):
            release(root, name)
    assert held(root) and release(root, name)[2]
    assert git("worktree", "remove", "--force", str(tree)).returncode and tree.is_dir()


def test_change_during_review_refuses(root, monkeypatch):
    name = retained(root, monkeypatch, "unknown")

    def changed(_):
        rec = eph.read(root, name)
        rec["terminal_verification"]["state"] = "flagged"
        eph.write(root, rec)
        return False
    with pytest.raises(eph.Refused, match="evidence changed"):
        release(root, name, in_use=changed)
    assert "terminal_release" not in eph.read(root, name) and held(root)


def test_stale_writer_keeps_the_audit_and_damage_holds_the_slot(root, monkeypatch):
    name = retained(root, monkeypatch)
    stale = eph.read(root, name)
    release(root, name)
    eph.write(root, stale)
    rec = eph.read(root, name)
    assert tr.released(rec) and not held(root)
    for damage in (dict(proof="0" * 64), dict(actor=""), dict(reason=None), dict(at=True)):
        assert not tr.released(dict(rec, terminal_release={**rec["terminal_release"], **damage}))
    assert not tr.released(dict(rec, terminal_release="yes"))
    assert not tr.released(dict(rec, state="live"))
    path = eph.record_path(root, name)
    path.write_text(json.dumps(dict(rec, terminal_release={})))
    assert held(root)
    lines = eph.reap(root, now=1500, pane_alive=lambda _: False, end=lambda *_: pytest.fail("ended"))
    assert f"{name}: release record invalid; slot and evidence retained" in lines


def test_command_authority_dry_run_and_kick(root, monkeypatch, capsys):
    name = retained(root, monkeypatch)
    before = eph.read(root, name)
    kicks = []
    monkeypatch.setattr(eph, "account_slot_released", lambda root, **_: kicks.append(root))
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(job_alive=lambda _: False))
    monkeypatch.setattr("shantytown.event_cleanup.in_use", lambda _: False)
    roles = dict(boss="administrator", chief="lead", hand="worker").get
    rules = SimpleNamespace(require_verified_identity=False)

    def run(actor, **kw):
        a = SimpleNamespace(**{**dict(root=root, release_slot=name, proof=None, reason="kept",
                                      dry_run=False), **kw})
        return cli._spawn_release_slot(a, rules, actor, roles)
    proof = tr.proof_of(before)
    for actor in ("chief", "hand", "nobody", name, None):
        with pytest.raises(eph.Refused):
            run(actor, proof=proof)
    with pytest.raises(eph.Refused, match="protected UID"):
        cli._spawn_release_slot(SimpleNamespace(root=root), SimpleNamespace(
            require_verified_identity=True), None, roles)
    assert run("boss", dry_run=True) == cli.OK
    assert proof in capsys.readouterr().out
    assert eph.read(root, name) == before and not kicks
    assert run("boss", proof=proof) == run("boss", proof=proof) == cli.OK
    assert kicks == [root, root] and tr.released(eph.read(root, name))
