"""Job SSH uses owned config for direct commands and git, without a connection."""
import json
import os
import shutil
import stat
import subprocess

import pytest

from shantytown import ephemeral as eph


@pytest.fixture
def job(tmp_path, monkeypatch):
    if not shutil.which("ssh", path=os.defpath):
        pytest.skip("OpenSSH is unavailable")
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", os.defpath)
    return dict(name="eph-task-abcdef", job="task", harness="codex", workspace=str(ws)), home


def test_shell_and_git_skip_system_includes_and_keep_user_settings(job):
    rec, home = job
    config = home / ".ssh" / "config"
    original = ('Include /etc/ssh/ssh_config.d/*.conf\nInclude snippets/*\n'
                'Host test.invalid\n  HostName target.invalid\n  User operator\n'
                '  IdentityFile ~/.ssh/existing-key\n  StrictHostKeyChecking yes\n')
    config.write_text(original)
    snippets = home / ".ssh" / "snippets"
    snippets.mkdir()
    (snippets / "one").write_text('Include=/etc/ssh/ssh_config.d/*.conf\nHost *\n  Port 2222\n')
    eph.write_codex_job_ssh(rec)
    env = {**os.environ, **eph.codex_job_ssh_env(rec)}
    # Exercise a shell's PATH lookup, then Git's shell-interpreted command.
    for command in ('ssh -vvG test.invalid', '$GIT_SSH_COMMAND -vvG test.invalid'):
        result = subprocess.run(["/bin/sh", "-c", command], env=env, text=True,
                                capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert "hostname target.invalid" in result.stdout
        assert "user operator" in result.stdout
        assert "port 2222" in result.stdout
        assert "identityfile ~/.ssh/existing-key" in result.stdout
        assert "stricthostkeychecking true" in result.stdout
        assert "/etc/ssh/ssh_config" not in result.stderr
    assert config.read_text() == original
    base = home.parent / "workspace" / ".work" / "job-env" / "ssh"
    assert not list(base.rglob("*key*"))
    assert stat.S_IMODE((base / "config").stat().st_mode) == 0o600
    assert stat.S_IMODE((base / "bin" / "ssh").stat().st_mode) == 0o700


def test_missing_user_config_still_uses_owned_empty_config(job):
    rec, _ = job
    eph.write_codex_job_ssh(rec)
    result = subprocess.run(["ssh", "-G", "test.invalid"],
                            env={**os.environ, **eph.codex_job_ssh_env(rec)},
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "stricthostkeychecking ask" in result.stdout


def test_generated_env_survives_daemon_allowlist(job, tmp_path):
    rec, _ = job
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path)
    home = tmp_path / "daemon"
    home.mkdir()
    (home / eph.CODEX_SANDBOX_FILE).write_text(json.dumps({"name": rec["name"], "args": args}))
    assert eph.codex_daemon_sandbox_args(rec["name"], home)[-len(args):] == args
    for key, value in eph.codex_job_ssh_env(rec).items():
        assert f"shell_environment_policy.set.{key}=" + json.dumps(value) in args


@pytest.mark.parametrize("target", ["ssh", "ssh/config", "ssh/bin", "ssh/bin/ssh"])
def test_symlinks_refuse_without_touching_target(job, tmp_path, target):
    rec, _ = job
    outside = tmp_path / "outside"
    outside.mkdir()
    path = tmp_path / "workspace" / ".work" / "job-env" / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside)
    with pytest.raises(eph.Refused):
        eph.write_codex_job_ssh(rec)
    assert list(outside.iterdir()) == []


def test_include_cycle_refuses(job):
    rec, home = job
    (home / ".ssh" / "config").write_text("Include config\n")
    with pytest.raises(eph.Refused, match="recursive"):
        eph.write_codex_job_ssh(rec)


def test_unexpanded_include_token_refuses(job):
    rec, home = job
    (home / ".ssh" / "config").write_text("Include %d/config\n")
    with pytest.raises(eph.Refused, match="unsupported token"):
        eph.write_codex_job_ssh(rec)


def test_job_config_is_idempotent_but_never_overwritten(job):
    rec, home = job
    eph.write_codex_job_ssh(rec)
    eph.write_codex_job_ssh(rec)
    (home / ".ssh" / "config").write_text("Host changed\n")
    with pytest.raises(eph.Refused, match="different content"):
        eph.write_codex_job_ssh(rec)
