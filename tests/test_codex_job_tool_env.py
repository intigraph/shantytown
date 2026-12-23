"""aegis-js1: job tool shells get job-local runtime, ansible and uv directories."""
import json
import os
import re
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
    short = eph.job_tmpdir(dict(name="eph-task-abc123", workspace=str(tmp_path / "ws")))
    assert env == {"XDG_RUNTIME_DIR": str(short / "run"),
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


def test_tool_env_args_pass_the_launch_allowlist(tmp_path, real_job_tmp):
    rec = _rec(tmp_path)
    args = []
    for key, value in eph.codex_job_tool_env(rec).items():
        args += ["-c", f"shell_environment_policy.set.{key}=" + json.dumps(value)]
    assert len(args) == 18
    for i in range(1, len(args), 2):
        assert eph._SANDBOX_ARG.fullmatch(args[i]), args[i]


def test_production_job_tmpdir_is_a_short_fixed_name_under_tmp(tmp_path, real_job_tmp):
    path = str(eph.job_tmpdir(_rec(tmp_path)))
    assert re.fullmatch(r"/tmp/stj-[0-9a-f]{16}", path)
    for arg in (f'TMPDIR="{path}"', f'XDG_RUNTIME_DIR="{path}/run"'):
        assert eph._SANDBOX_ARG.fullmatch("shell_environment_policy.set." + arg)
        assert not eph._SANDBOX_ARG.fullmatch("shell_environment_policy.set." + arg.replace("/tmp/", "/tmp/x/"))


@pytest.mark.parametrize("arg", [
    'shell_environment_policy.set.XDG_RUNTIME_DIR="/run/user/1000"',
    'shell_environment_policy.set.XDG_RUNTIME_DIR="/tmp/stj-0123456789abcdef/elsewhere"',
    'shell_environment_policy.set.XDG_RUNTIME_DIR="/tmp/stj-0123456789abcdef"',
    'shell_environment_policy.set.PATH="/x/.work/job-env/run"',
    'shell_environment_policy.set.UV_CACHE_DIR="/x/.work/job-env/elsewhere"',
    'shell_environment_policy.set.ANSIBLE_LOCAL_TEMP="/x/.work/job-env/run; rm -rf /"',
])
def test_tampered_tool_env_is_refused_by_the_allowlist(arg, real_job_tmp):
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


@pytest.mark.parametrize("workspace_result", ["removed", "kept (holds work)", "kept (cleanup uncertain)"])
def test_short_tmpdir_binds_socket_and_is_independent_of_workspace_teardown(tmp_path, monkeypatch, workspace_result):
    import socket
    rec = _rec(tmp_path)
    rec.update(state=eph.LIVE)
    eph.make_job_tmpdir(rec)
    path = eph.job_tmpdir(rec)
    assert len(os.fsencode(path)) <= 108 - 40
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path / "x.sock"))
    eph.write(tmp_path, rec)
    monkeypatch.setattr(eph, "_try_remove_workspace", lambda *a, **kw: workspace_result)
    eph.teardown(tmp_path, rec["name"], kill_session=lambda _: None)
    assert not path.exists()
    done = eph.read(tmp_path, rec["name"])
    assert done["workspace_teardown"] == workspace_result
    assert done["tmpdir_teardown"] == "removed"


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


@pytest.mark.parametrize("collision", ["symlink", "mode"])
def test_retained_workspace_does_not_bypass_tmpdir_identity_checks(tmp_path, monkeypatch, collision):
    rec = _rec(tmp_path, state=eph.LIVE)
    path = eph.job_tmpdir(rec)
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep"
    marker.write_text("external data")
    if collision == "symlink":
        path.symlink_to(outside, target_is_directory=True)
    else:
        path.mkdir(mode=0o755)
        path.chmod(0o755)
    eph.write(tmp_path, rec)
    monkeypatch.setattr(eph, "_try_remove_workspace", lambda *a, **kw: "kept (holds work)")
    try:
        done = eph.teardown(tmp_path, rec["name"], kill_session=lambda _: None)
        assert done["tmpdir_teardown"] == "kept (TMPDIR identity uncertain)"
        assert marker.read_text() == "external data"
        assert (path.is_symlink() if collision == "symlink" else path.is_dir())
    finally:
        if path.is_symlink():
            path.unlink()
        else:
            path.rmdir()


@pytest.mark.parametrize("job", ["task", "review"])
@pytest.mark.parametrize("operator", [None, "2", "line-tables-only"])
@pytest.mark.parametrize("override_key", ["CARGO_PROFILE_DEV_DEBUG", "CARGO_PROFILE_TEST_DEBUG"])
def test_rust_build_defaults_reach_job_shells_and_operator_wins(tmp_path, monkeypatch, job, operator, override_key):
    keys = ("CARGO_PROFILE_DEV_DEBUG", "CARGO_PROFILE_TEST_DEBUG")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    if operator is not None:
        monkeypatch.setenv(override_key, operator)
    args = eph.codex_daemon_sandbox_args(f"eph-{job}-abc123", tmp_path)
    settings = dict(arg.split("=", 1) for arg in args[1::2])
    for key in keys:
        assert json.loads(settings[f"shell_environment_policy.set.{key}"]) == (
            operator if key == override_key and operator is not None else "0")
    assert not list(tmp_path.iterdir())  # Scalar settings must never create directories.


def test_rust_defaults_do_not_affect_regular_crew(tmp_path):
    assert eph.codex_daemon_sandbox_args("regular-worker", tmp_path) == []


@pytest.mark.parametrize("job", ["task", "review", "merge", "triage"])
@pytest.mark.parametrize("operator", [None, "1", "4"])
@pytest.mark.parametrize("override_key", ["CARGO_BUILD_JOBS", "RUST_TEST_THREADS"])
def test_rust_parallelism_defaults_reach_job_shells(tmp_path, monkeypatch, job, operator, override_key):
    keys = ("CARGO_BUILD_JOBS", "RUST_TEST_THREADS")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    if operator is not None:
        monkeypatch.setenv(override_key, operator)
    args = eph.codex_daemon_sandbox_args(f"eph-{job}-abc123", tmp_path)
    settings = dict(arg.split("=", 1) for arg in args[1::2])
    for key in keys:
        assert json.loads(settings[f"shell_environment_policy.set.{key}"]) == (
            operator if key == override_key and operator is not None else "2")
    assert not list(tmp_path.iterdir())


def test_rust_job_brief_requests_focused_targets():
    assert "cargo test -p <crate> --test <name>" in eph._COMMON
    assert "unless the item asks\nfor the full suite" in eph._COMMON


def test_runtime_dir_keeps_the_user_manager_socket_under_the_unix_limit(tmp_path):
    # A 136-byte worktree runtime dir made `systemd-run --user --scope` fail
    # with E2BIG: systemd builds $XDG_RUNTIME_DIR/systemd/private from it.
    deep = tmp_path / ("w" * 80)
    deep.mkdir()
    rec = _rec(deep)
    runtime = eph.codex_job_tool_env(rec)["XDG_RUNTIME_DIR"]
    assert len(os.fsencode(runtime + "/systemd/private")) < 108
    workspace_runtime = str(deep / "ws" / ".work" / "job-env" / "run")
    assert len(os.fsencode(workspace_runtime + "/systemd/private")) >= 108


def test_runtime_dir_links_the_bus_and_user_manager_to_the_real_runtime(tmp_path):
    rec = _rec(tmp_path)
    real = tmp_path / "real-run"
    (real / "systemd").mkdir(parents=True)
    try:
        eph.make_job_runtime_dir(rec, real=real)
        run = eph.job_tmpdir(rec) / "run"
        assert str(run) == eph.codex_job_tool_env(rec)["XDG_RUNTIME_DIR"]
        assert stat.S_IMODE(os.lstat(run).st_mode) == 0o700
        assert os.readlink(run / "bus") == str(real / "bus")
        assert os.readlink(run / "systemd") == str(real / "systemd")
        # A relaunch is idempotent and repoints a stale link.
        os.unlink(run / "bus")
        os.symlink("/elsewhere/bus", run / "bus")
        eph.make_job_runtime_dir(rec, real=real)
        assert os.readlink(run / "bus") == str(real / "bus")
    finally:
        eph.remove_job_tmpdir(rec)
    assert real.exists() and (real / "systemd").exists()


def test_a_non_link_runtime_entry_refuses(tmp_path):
    rec = _rec(tmp_path)
    try:
        eph.make_job_tmpdir(rec)
        run = eph.job_tmpdir(rec) / "run"
        run.mkdir(mode=0o700)
        (run / "systemd").mkdir()
        with pytest.raises(eph.Refused):
            eph.make_job_runtime_dir(rec, real=tmp_path / "real-run")
    finally:
        eph.remove_job_tmpdir(rec)


def test_writing_the_sandbox_creates_the_linked_runtime_dir(tmp_path, monkeypatch):
    rec = _rec(tmp_path)
    monkeypatch.setattr(eph, "codex_job_sandbox",
                        lambda r, unattended, cache_home=None: ["-c", 'sandbox_mode="workspace-write"'])
    monkeypatch.setattr(eph, "controller_runtime_dir", lambda: tmp_path / "real-run")
    try:
        eph.write_codex_job_sandbox(rec, tmp_path / "home", unattended=False,
                                    cache_home=tmp_path / "cache")
        run = eph.job_tmpdir(rec) / "run"
        assert os.readlink(run / "systemd") == str(tmp_path / "real-run" / "systemd")
    finally:
        eph.remove_job_tmpdir(rec)
