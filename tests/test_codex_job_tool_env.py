"""aegis-js1: job tool shells get job-local runtime, ansible and uv directories."""
import json
import os
import stat

import pytest

from shantytown import ephemeral as eph


def _rec(tmp_path, **kw):
    ws = tmp_path / "ws"
    ws.mkdir()
    rec = dict(name="eph-task-abc123", harness="codex", job="task", workspace=str(ws))
    rec.update(kw)
    return rec


def test_tool_env_is_inside_the_job_worktree_scratch(tmp_path):
    env = eph.codex_job_tool_env(_rec(tmp_path))
    base = (tmp_path / "ws" / ".work" / "job-env").absolute()
    assert env == {"XDG_RUNTIME_DIR": str(base / "run"),
                   "ANSIBLE_LOCAL_TEMP": str(base / "ansible-local"),
                   "ANSIBLE_REMOTE_TEMP": str(base / "ansible-remote"),
                   "UV_CACHE_DIR": str(base / "uv-cache")}


def test_no_workspace_or_a_quoting_path_gives_no_env(tmp_path):
    assert eph.codex_job_tool_env(dict(name="eph-task-x", harness="codex")) == {}
    odd = tmp_path / "has space"
    odd.mkdir()
    assert eph.codex_job_tool_env(dict(name="eph-task-x", workspace=str(odd))) == {}


def test_tool_env_args_pass_the_launch_allowlist(tmp_path):
    rec = _rec(tmp_path)
    args = []
    for key, value in eph.codex_job_tool_env(rec).items():
        args += ["-c", f"shell_environment_policy.set.{key}=" + json.dumps(value)]
    assert len(args) == 8
    for i in range(1, len(args), 2):
        assert eph._SANDBOX_ARG.fullmatch(args[i]), args[i]


@pytest.mark.parametrize("arg", [
    'shell_environment_policy.set.XDG_RUNTIME_DIR="/run/user/1000"',
    'shell_environment_policy.set.PATH="/x/.work/job-env/run"',
    'shell_environment_policy.set.UV_CACHE_DIR="/x/.work/job-env/elsewhere"',
    'shell_environment_policy.set.ANSIBLE_LOCAL_TEMP="/x/.work/job-env/run; rm -rf /"',
])
def test_tampered_tool_env_is_refused_by_the_allowlist(arg):
    assert not eph._SANDBOX_ARG.fullmatch(arg)


def test_writing_the_sandbox_creates_owner_only_tool_dirs(tmp_path, monkeypatch):
    rec = _rec(tmp_path)
    home = tmp_path / "daemon-home"
    monkeypatch.setattr(eph, "codex_job_sandbox",
                        lambda r, unattended, cache_home=None: ["-c", 'sandbox_mode="workspace-write"'])
    eph.write_codex_job_sandbox(rec, home, unattended=False, cache_home=tmp_path / "cache")
    for directory in eph.codex_job_tool_env(rec).values():
        assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700, directory
