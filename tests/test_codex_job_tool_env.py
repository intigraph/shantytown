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
                   "ANSIBLE_HOME": str(base / "ansible-home"),
                   "npm_config_cache": str(base / "npm-cache"),
                   "UV_CACHE_DIR": str(base / "uv-cache"),
                   "CARGO_HOME": str(base / "cargo"),
                   "GOCACHE": str(base / "go-cache"),
                   "TMPDIR": str(eph.job_tmpdir(dict(name="eph-task-abc123", workspace=str(tmp_path / "ws"))))}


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
    assert len(args) == 18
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


def test_an_existing_permissive_tool_dir_is_tightened_to_0700(tmp_path):
    rec = _rec(tmp_path)
    run = tmp_path / "ws" / ".work" / "job-env" / "run"
    run.mkdir(parents=True)
    os.chmod(run, 0o755)
    os.chmod(run.parent, 0o755)
    eph.make_job_tool_dirs(rec["workspace"], eph.codex_job_tool_env(rec).values())
    assert stat.S_IMODE(os.stat(run).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(run.parent).st_mode) == 0o700


@pytest.mark.parametrize("link", [".work", ".work/job-env", ".work/job-env/run"])
def test_a_symlink_anywhere_in_the_chain_refuses(tmp_path, link):
    rec = _rec(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = tmp_path / "ws" / link
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(outside)
    with pytest.raises(eph.Refused):
        eph.make_job_tool_dirs(rec["workspace"], eph.codex_job_tool_env(rec).values())
    assert list(outside.iterdir()) == []


def test_a_regular_file_in_place_of_a_dir_refuses(tmp_path):
    rec = _rec(tmp_path)
    (tmp_path / "ws" / ".work").write_text("x")
    with pytest.raises(eph.Refused):
        eph.make_job_tool_dirs(rec["workspace"], eph.codex_job_tool_env(rec).values())


def test_short_tmpdir_binds_socket_and_is_removed_at_teardown(tmp_path, monkeypatch):
    import socket
    rec = _rec(tmp_path)
    rec.update(state=eph.LIVE)
    eph.make_job_tmpdir(rec)
    path = eph.job_tmpdir(rec)
    assert len(os.fsencode(path)) <= 108 - 40
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path / "x.sock"))
    eph.write(tmp_path, rec)
    monkeypatch.setattr(eph, "_try_remove_workspace", lambda *a, **kw: "kept (holds work)")
    eph.teardown(tmp_path, rec["name"], kill_session=lambda _: None)
    assert not path.exists()


def test_short_tmpdir_is_a_writable_root(tmp_path):
    rec = _rec(tmp_path)
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path)
    roots = json.loads(next(a.split("=", 1)[1] for a in args
                            if a.startswith("sandbox_workspace_write.writable_roots=")))
    assert str(eph.job_tmpdir(rec)) in roots


@pytest.mark.parametrize("collision", ["symlink", "foreign", "mode"])
def test_short_tmpdir_collision_refuses_launch(tmp_path, monkeypatch, collision):
    rec = _rec(tmp_path)
    path = eph.job_tmpdir(rec)
    if collision == "symlink":
        path.symlink_to(tmp_path, target_is_directory=True)
    else:
        path.mkdir(mode=0o700)
        if collision == "mode":
            path.chmod(0o755)
        else:
            monkeypatch.setattr(eph.os, "getuid", lambda: os.stat(path).st_uid + 1)
    try:
        with pytest.raises(eph.Refused):
            eph.write_codex_job_sandbox(rec, tmp_path / "daemon", unattended=False,
                                        cache_home=tmp_path / "cache")
    finally:
        if path.is_symlink():
            path.unlink()
        else:
            path.rmdir()


@pytest.mark.parametrize("value", ["o/n", True, ["bad repo"], [7]])
def test_invalid_internal_repo_designations_refuse(tmp_path, value):
    from shantytown import config
    with pytest.raises(config.ConfigError):
        config._ephemeral(tmp_path / "config.toml", {"internal_repos": value})


def test_internal_repo_designations_are_explicit(tmp_path):
    from shantytown import config
    assert config._ephemeral(tmp_path, {}).internal_repos == ()
    assert config._ephemeral(tmp_path, {"internal_repos": ["o/n"]}).internal_repos == ("o/n",)
