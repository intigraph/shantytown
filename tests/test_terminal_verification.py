"""Offline controller lifecycle with a synthetic adapter and independent HOME."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from shantytown import config, ephemeral as eph, terminal_verification as tv


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "shantytown.toml").write_text(
        '[ephemeral.terminal_verifiers."sample-1"]\n'
        'adapter = "check.py"\nspec = "sample.json"\nend = 1200\n')
    return tmp_path


def plan(root, item="sample-1", now=1000, ticket=None):
    return eph.plan(eph.Request(job="task", item=item, repo="owner/repo"),
                    root=root, policy=config.load(root).ephemeral, actor=None,
                    administrator="boss", host=None, now=now,
                    role_of=lambda _: "administrator", ticket=ticket)


def teardown(root, name, alive=False):
    return eph.teardown(root, name, kill_session=lambda _: None, session_exists=lambda _: alive)


def ended(root, cause="report"):
    rec = plan(root)
    eph.write(root, rec)
    eph.record_result(root, rec["name"], "done" if cause == "report" else "failed",
                      "", cause, 1200 if cause == "timeout" else 1100)
    return rec["name"]


def test_scope_end_and_unrelated_job(root, monkeypatch):
    rec = plan(root)
    assert rec["deadline"] == 1200
    with pytest.raises(eph.Refused, match="expired"):
        plan(root, now=1200)
    monkeypatch.setattr(tv, "_invoke", lambda *_: pytest.fail("unrelated verifier"))
    other = plan(root, "sample-10")
    assert "terminal_scope" not in other and other["deadline"] > 1200
    eph.write(root, other)
    assert teardown(root, other["name"])["state"] == eph.DONE


@pytest.mark.parametrize("value", ["../check.py", "/tmp/check.py", "a b", ""])
def test_no_adapter_paths(root, value):
    path = root / "shantytown.toml"
    path.write_text(path.read_text().replace("check.py", value))
    with pytest.raises(config.ConfigError, match="terminal_verifiers"):
        plan(root)


@pytest.mark.parametrize("cause", ["report", "timeout", "launch failed", "died"])
def test_verification_precedes_cleanup_and_survives_crash(root, monkeypatch, cause):
    name = ended(root, cause)
    calls = []

    def invoke(root, snapshot):
        assert not eph.lock_held(root)
        assert snapshot["result"]["cause"] == cause
        assert set(snapshot["terminal_reconciliation"]) == {"key", "result"}
        calls.append("verify")
        return "verified"

    def cleanup(*args, **kwargs):
        assert eph.read(root, name)["terminal_verification"]["state"] == "verified"
        calls.append("cleanup")
        if len(calls) == 2:
            raise OSError("interrupted")
        return {}

    monkeypatch.setattr(tv, "_invoke", invoke)
    monkeypatch.setattr(eph, "_teardown_io", cleanup)
    with pytest.raises(OSError, match="interrupted"):
        teardown(root, name)
    assert teardown(root, name)["state"] == eph.DONE
    assert teardown(root, name)["state"] == eph.DONE
    assert calls == ["verify", "cleanup", "cleanup", "verify"]


@pytest.mark.parametrize("code,state", [(0, "verified"), (2, "flagged"), (3, "not-admitted"),
                                        (4, "pending"), (9, "unknown")])
def test_isolated_terminal_contract(root, monkeypatch, code, state):
    name = ended(root)
    adapters = root / "adapters"
    adapters.mkdir()
    monkeypatch.setattr(tv, "ADAPTERS", adapters)
    monkeypatch.setattr(tv, "_trusted", lambda _: True)
    monkeypatch.setenv("UNRELATED_SECRET", "test")
    specs = root / "terminal-specs"
    specs.mkdir()
    spec = specs / "sample.json"
    spec.write_text("{}")
    (adapters / "check.py").write_text(f"""
import os, sys, json
from pathlib import Path
assert Path.cwd() == Path("/") and sys.flags.isolated
assert "UNRELATED_SECRET" not in os.environ
assert sys.argv[1:] == ["terminal", "--ledger-root", "{root}/ephemeral",
                       "--job", "{name}", "--spec", "{spec}"]
row = json.loads(Path(sys.argv[3], sys.argv[5] + ".json").read_text())
assert row["state"] in ("ending", "done") and row["result"] == row["terminal_reconciliation"]["result"]
Path("{root}/called").touch()
sys.exit({code})
""")
    if code:
        monkeypatch.setattr(eph, "_teardown_io", lambda *a, **kw: pytest.fail("disposed"))
        with pytest.raises(eph.Refused, match="evidence retained"):
            teardown(root, name)
    else:
        teardown(root, name)
    rec = eph.read(root, name)
    assert (root / "called").exists()
    assert rec["state"] == (eph.ENDING if code else eph.DONE)
    assert rec["terminal_verification"]["state"] == state


def test_unproven_stop_missing_input_and_recovery(root, monkeypatch):
    name = ended(root)
    for alive in (None, True):
        with pytest.raises(eph.Refused, match="termination unproven"):
            teardown(root, name, alive)
    with pytest.raises(eph.Refused, match="unknown"):
        teardown(root, name)
    def timeout(*_):
        raise subprocess.TimeoutExpired("check", 30)
    monkeypatch.setattr(tv, "_invoke", timeout)
    with pytest.raises(eph.Refused, match="unknown"):
        teardown(root, name)
    monkeypatch.setattr(tv, "_invoke", lambda *_: "verified")
    eph.reap(root, now=1300, pane_alive=lambda _: False,
             end=lambda name, *_: teardown(root, name))
    assert eph.read(root, name)["state"] == eph.DONE


def test_invalid_outbox_and_requeue_cannot_bypass_verification(root):
    rec = plan(root)
    eph.write(root, rec)
    name = rec["name"]
    with pytest.raises(eph.Refused, match="terminal result"):
        eph.teardown(root, name, kill_session=lambda _: None, requeue={})
    rec = eph.record_result(root, name, "failed", "", "timeout", 1200)
    rec["terminal_reconciliation"]["key"] = "wrong"
    eph.write(root, rec)
    with pytest.raises(eph.Refused, match="binding"):
        teardown(root, name)
    assert eph.read(root, name)["state"] == eph.ENDING


def test_expiry_calls_verifier_before_disposal_and_replays_pending(root, monkeypatch):
    rec = plan(root)
    rec["state"] = eph.LIVE
    eph.write(root, rec)
    name = rec["name"]
    calls = []

    def verify(root, snapshot):
        assert snapshot["result"]["verdict"] == "failed"
        assert snapshot["result"]["cause"] == "timeout"
        calls.append(snapshot["terminal_reconciliation"]["key"])
        return "pending" if len(calls) == 1 else "verified"

    def end(name, verdict, cause):
        if verdict:
            eph.record_result(root, name, verdict, "", cause, 1200)
        try:
            teardown(root, name)
        except eph.Refused:
            return False

    monkeypatch.setattr(tv, "_invoke", verify)
    eph.reap(root, now=1200, pane_alive=lambda _: True, end=end)
    assert eph.read(root, name)["terminal_verification"]["state"] == "pending"
    eph.reap(root, now=1201, pane_alive=lambda _: False, end=end)
    assert eph.read(root, name)["state"] == eph.DONE
    # Pending, verified, then the final check, all bound to one result.
    assert len(calls) == 3 and len(set(calls)) == 1


def test_worktree_adapter_symlink_is_never_executed(root, monkeypatch):
    name = ended(root)
    adapters = root / "adapters"
    adapters.mkdir()
    monkeypatch.setattr(tv, "ADAPTERS", adapters)
    worktree = root / "worktree"
    worktree.mkdir()
    script = worktree / "check.py"
    script.write_text("raise SystemExit(0)")
    (adapters / "check.py").symlink_to(script)
    with pytest.raises(eph.Refused, match="unsafe-input"):
        teardown(root, name)
    assert eph.read(root, name)["state"] == eph.ENDING


def test_flag_replay_and_scope_removal_retain_evidence(root, monkeypatch):
    name = ended(root)
    (root / "shantytown.toml").unlink()
    with pytest.raises(eph.Refused, match="scope-mismatch"):
        teardown(root, name)
    monkeypatch.setattr(tv, "_invoke", lambda *_: "flagged")
    with pytest.raises(eph.Refused, match="flagged"):
        teardown(root, name)
    monkeypatch.setattr(tv, "_invoke", lambda *_: pytest.fail("duplicate flag"))
    with pytest.raises(eph.Refused, match="flagged"):
        teardown(root, name)


PHASED = """
import json, sys
from pathlib import Path
row = json.loads(Path(sys.argv[3], sys.argv[5] + ".json").read_text())
proof = Path(row["workspace"], "proof")
with open("{root}/phases", "a") as log:
    log.write(row["state"] + "\\n")
if row["state"] == "ending":
    sys.exit(0 if proof.exists() else 4)
receipt = row["terminal_verification"]
clean = row.get("torn_down_at") and row["external_cleanup"] == []
sys.exit(0 if receipt["state"] == "verified" and not proof.exists() and clean else 4)
"""


@pytest.fixture
def phased(root, monkeypatch):
    """A real subprocess adapter that needs the proof first and the teardown second."""
    adapters = root / "adapters"
    adapters.mkdir()
    (adapters / "check.py").write_text(PHASED.format(root=root))
    (root / "terminal-specs").mkdir()
    (root / "terminal-specs" / "sample.json").write_text("{}")
    monkeypatch.setattr(tv, "ADAPTERS", adapters)
    monkeypatch.setattr(tv, "_trusted", lambda _: True)
    leftovers = []

    def cleanup(root, name, rec, **kwargs):
        (root / "work" / "proof").unlink()
        (root / "work").rmdir()
        return {"external_cleanup": list(leftovers)}
    monkeypatch.setattr(eph, "_teardown_io", cleanup)
    (root / "work").mkdir()
    (root / "work" / "proof").touch()

    def start(cause):
        name = ended(root, cause)
        rec = eph.read(root, name)
        rec["workspace"] = str(root / "work")
        eph.write(root, rec)
        return name
    return start, leftovers, lambda: (root / "phases").read_text().split()


@pytest.mark.parametrize("cause", ["report", "timeout"])
def test_proof_then_teardown_evidence_and_replay(root, phased, cause):
    start, _, phases = phased
    name = start(cause)
    rec = teardown(root, name)
    assert rec["state"] == eph.DONE and tv.finalized(rec)
    assert rec["terminal_verification"]["state"] == "verified"
    assert rec["terminal_finalization"]["binding"]["torn_down_at"] == rec["torn_down_at"]
    assert teardown(root, name) == rec
    eph.reap(root, now=1300, pane_alive=lambda _: False,
             end=lambda *_: pytest.fail("finalized job replayed"))
    assert phases() == ["ending", "done"]


def test_unclean_teardown_is_not_released(root, phased):
    from shantytown import ephemeral_archive, submission_trace_retention, terminal_reconciliation
    start, leftovers, phases = phased
    leftovers.append({"reason": "cleanup unknown"})
    name = start("report")
    with pytest.raises(eph.Refused, match="finalization pending"):
        teardown(root, name)
    rec = eph.read(root, name)
    assert rec["state"] == eph.DONE and not tv.finalized(rec)
    assert "final terminal" in ephemeral_archive.keep_reason(root, rec, 10**10)
    (root / "ephemeral" / "reconciliation-enabled").write_text("v1\n")
    assert terminal_reconciliation.consume(root, name, None) == "final-verification-pending"
    directory = os.open(root / "ephemeral", os.O_RDONLY)
    try:
        assert submission_trace_retention._custody(
            directory, name, name, lambda _: False, 10**10)[0] == "final-verification-pending"
    finally:
        os.close(directory)
    # Reap replays the final check only; disposal would fail on the absent proof.
    rec["external_cleanup"] = []
    eph.write(root, rec)
    lines = eph.reap(root, now=1300, pane_alive=lambda _: False,
                     end=lambda name, *_: teardown(root, name))
    assert any("final terminal verification pending" in line for line in lines)
    assert tv.finalized(eph.read(root, name))
    assert phases() == ["ending", "done", "done"]


def test_crash_before_finalization_is_recovered(root, phased, monkeypatch):
    start, _, phases = phased
    name = start("report")
    real = tv.finalize
    def crash(*_):
        raise OSError("interrupted")
    monkeypatch.setattr(tv, "finalize", crash)
    with pytest.raises(OSError, match="interrupted"):
        teardown(root, name)
    monkeypatch.setattr(tv, "finalize", real)
    assert eph.read(root, name)["state"] == eph.DONE
    assert tv.finalized(teardown(root, name))
    assert phases() == ["ending", "done"]


def test_final_check_needs_the_pre_disposal_receipt(root, phased):
    start, _, phases = phased
    name = start("report")
    rec = eph.read(root, name)
    rec.update(state=eph.DONE, torn_down_at=1150)
    eph.write(root, rec)
    with pytest.raises(eph.Refused, match="pre-disposal receipt"):
        teardown(root, name)
    assert not (root / "phases").exists()


def test_adapter_that_only_accepts_done_never_loses_its_workspace(root, phased):
    start, _, _ = phased
    (root / "adapters" / "check.py").write_text(
        PHASED.format(root=root).replace("0 if proof.exists() else 4", "4"))
    name = start("report")
    with pytest.raises(eph.Refused, match="verification pending"):
        teardown(root, name)
    assert eph.read(root, name)["state"] == eph.ENDING
    assert (root / "work" / "proof").exists()


def test_detached_teardown_uses_user_site_install_not_the_job_checkout(tmp_path, monkeypatch):
    base, checkout = tmp_path / "base", tmp_path / "checkout"
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONUSERBASE"] = str(base)
    # A virtual environment has no user site, so ask its base interpreter.
    python = getattr(sys, "_base_executable", None) or sys.executable
    site = Path(subprocess.check_output(
        [python, "-c", "import site; print(site.getusersitepackages())"],
        env=env, text=True).strip())
    for directory, marker in ((site, "installed"), (checkout, "untrusted")):
        package = directory / "shantytown"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "ephemeral.py").write_text(f"print({marker!r})")
    calls = []
    with monkeypatch.context() as patch:
        patch.setattr(eph.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
        eph.detached_teardown(tmp_path, "job", delay=0)
    result = subprocess.run([python, *calls[0][1:]], cwd=checkout, env=env,
                            capture_output=True, text=True)
    assert result.stdout.strip() == "installed", result.stderr
