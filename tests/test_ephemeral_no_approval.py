"""Bound jobs cannot answer an approval picker; refusal must stay automatic."""
import shlex
import tempfile

import pytest
from shantytown import codex_daemon, ephemeral as eph, harness
from shantytown.protocols import Agent


@pytest.mark.parametrize('remote', [False, True])
@pytest.mark.parametrize('job', ['task', 'triage', 'review', 'merge'])
def test_bound_codex_job_never_prompts_without_widening_sandbox(tmp_path, monkeypatch, remote, job):
    # The per-card Remote Control socket lives under XDG_RUNTIME_DIR (else
    # ~/.cache); on hosted runners that path exceeds the 107-byte Unix socket
    # ceiling. Pin a short runtime dir so the test exercises approval policy,
    # not the runner's home-directory length.
    short=tempfile.mkdtemp(prefix='st',dir='/tmp')
    monkeypatch.setenv('XDG_RUNTIME_DIR',short)
    root=tmp_path/'.shanty';root.mkdir()
    (root/'shantytown.toml').write_text('[env]\nSHANTY_REMOTE_CONTROL = '+('"true"' if remote else '"false"')+'\n')
    cfg=root/'settings/codex/worker/config.toml'
    managed=cfg.parent/'packages/standalone/current/codex'
    managed.parent.mkdir(parents=True);managed.touch();managed.chmod(0o755)
    name='eph-'+job+'-abcdef'
    eph.write(root,dict(name=name,job=job,harness='codex',state=eph.LAUNCHING))
    line=harness.get('codex').launch(Agent(name=name,role='worker',workspace='/fixture'),str(cfg),root=root)
    assert '-c approval_policy="never"' in line
    assert 'sandbox_mode="danger-full-access"' not in line
    assert '--dangerously-bypass-approvals-and-sandbox' not in line
    assert 'remote-control' not in line
    assert line.count('approval_policy=') == 1
    assert "shell_environment_policy.set.CARGO_PROFILE_DEV_DEBUG=" in line
    assert "shell_environment_policy.set.CARGO_PROFILE_TEST_DEBUG=" in line


@pytest.mark.parametrize("program", ["codex", "claude"])
@pytest.mark.parametrize("name", ["raptor-abcdef", "eph-task-abcdef"])
def test_only_bound_jobs_skip_remote_control(tmp_path, monkeypatch, program, name):
    monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "true")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    cfg = tmp_path / "config.toml"
    managed = tmp_path / "packages/standalone/current/codex"
    managed.parent.mkdir(parents=True)
    managed.touch()
    card = Agent(name=name, role="worker", workspace="/fixture")
    launcher = harness.get(program)
    with tempfile.TemporaryDirectory(dir="/tmp") as short, monkeypatch.context() as patch:
        # Keep the server socket below the Unix path limit.
        patch.setenv("XDG_RUNTIME_DIR", short)
        unbound = launcher.launch(card, str(cfg), root=tmp_path)
        assert ("codex remote-control start" if program == "codex" else
                f"--remote-control {name}") in unbound

    record = dict(name=name, job="task", harness=program, state=eph.LIVE)
    eph.write(tmp_path, record)
    home = codex_daemon.runtime_home(name)
    if program == "codex":
        worker = tmp_path / "settings/codex/worker/packages/standalone/current/codex"
        worker.parent.mkdir(parents=True)
        worker.touch(mode=0o755)
        assert eph.write_codex_job_sandbox(record, home, unattended=False, cache_home=tmp_path)
    line = launcher.launch(card, str(cfg), root=tmp_path)
    assert "remote-control" not in line
    if program == "codex":
        assert "--remote " not in line
        args = eph.codex_daemon_sandbox_args(name, home)
        assert "sandbox_workspace_write.network_access=true" in args
        assert shlex.join(args) in line
        assert 'approval_policy="never"' in line


def test_missing_worker_package_refuses_job(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SHANTY_REMOTE_CONTROL", "true")
    name = "raptor-abcdef"
    eph.write(tmp_path, dict(name=name, job="task", harness="codex", state=eph.LAUNCHING))
    with pytest.raises(harness.Unsupported, match="executable worker Codex"):
        harness.get("codex").launch(Agent(name=name, role="worker"),
                                    str(tmp_path / "config.toml"), root=tmp_path)
    assert "Remote Control" not in capsys.readouterr().err


def test_unbound_ordinary_card_keeps_its_operator_policy(tmp_path):
    line=harness.get('codex').launch(Agent(name='ordinary',role='worker'),str(tmp_path/'config.toml'),root=tmp_path)
    assert 'approval_policy=' not in line


@pytest.mark.parametrize('change', [dict(state=eph.DONE), dict(name='eph-task-aaaaaa'), dict(harness='claude')])
def test_unbound_or_ended_record_does_not_change_policy(tmp_path, monkeypatch, change):
    record=dict(name='eph-task-abcdef', job='task', harness='codex', state=eph.LAUNCHING)
    record.update(change)
    monkeypatch.setattr(eph,'read',lambda root,name: record)
    line=harness.get('codex').launch(Agent(name='eph-task-abcdef',role='worker'),str(tmp_path/'config.toml'),root=tmp_path)
    assert 'approval_policy=' not in line
