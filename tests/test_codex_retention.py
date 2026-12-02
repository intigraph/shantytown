import json
import os
import fcntl

import pytest

from shantytown import codex_retention as retention


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "settings/codex/worker"
    releases = home / "packages/standalone/releases"
    releases.mkdir(parents=True)
    for version in ("0.150.0", "0.151.0", "0.152.0", "0.153.0", "0.154.0"):
        path = releases / (version + "-test-target")
        (path / "bin").mkdir(parents=True)
        (path / "bin/codex").write_bytes(b"payload" * 1000)
        (path / "codex").symlink_to("bin/codex")
        (path / "codex-package.json").write_text(json.dumps({
            "layoutVersion": 1, "version": version, "target": "test-target",
            "variant": "codex", "entrypoint": "bin/codex",
        }))
        for item in path.rglob("*"):
            os.utime(item, (1, 1), follow_symlinks=False)
        os.utime(path, (1, 1))
    (releases.parent / "current").symlink_to("releases/0.154.0-test-target")
    for name in ("auth.json", "config.toml", "history.jsonl", "state.sqlite"):
        (home / name).write_bytes(b"untouched witness")
    (home / "sessions").mkdir()
    (home / "sessions/witness").write_bytes(b"durable session")
    return home


def plan(home, keep=2, readers=lambda: set()):
    return retention.prune(home, keep, readers=readers)["plan"]


def execute(home, expected, readers=lambda: set(), keep=2):
    return retention.prune(home, keep, expected=expected, readers=readers)


def test_default_plan_is_read_only_and_execute_preserves_state(home):
    witnesses = [p for p in home.rglob("*") if p.is_file()
                 and "packages" not in p.parts]
    before = {str(p): (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns)
              for p in witnesses}
    expected = plan(home)
    assert expected["remove"] == ["0.150.0-test-target", "0.151.0-test-target"]
    assert all((home / "packages/standalone/releases" / p).exists()
               for p in expected["remove"])
    result = execute(home, expected)
    assert result["removed"] == expected["remove"] and result["freed_bytes"] > 0
    assert before == {str(p): (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns)
                      for p in witnesses}
    assert plan(home)["remove"] == []


def test_running_older_version_and_its_previous_are_retained(home):
    older = str(home / "packages/standalone/releases/0.151.0-test-target/bin/codex")
    expected = plan(home, readers=lambda: {older})
    assert expected["remove"] == []


def test_pointer_and_latest_launch_candidate_both_retained(home):
    current = home / "packages/standalone/current"
    current.unlink()
    current.symlink_to("releases/0.151.0-test-target")
    assert plan(home)["remove"] == []


def test_configurable_zero_previous_still_keeps_running_and_current(home):
    older = str(home / "packages/standalone/releases/0.151.0-test-target/bin/codex")
    expected = plan(home, 0, lambda: {older})
    assert expected["retained"] == ["0.151.0-test-target", "0.154.0-test-target"]
    assert len(expected["remove"]) == 3


@pytest.mark.parametrize("count", [-1, 21, True])
def test_invalid_count_refuses(home, count):
    with pytest.raises(retention.Refused):
        plan(home, count)


def test_fresh_payload_is_spared(home):
    old = home / "packages/standalone/releases/0.150.0-test-target/bin/codex"
    old.write_bytes(b"new build")
    assert "0.150.0-test-target" in plan(home)["retained"]


def test_external_payload_symlink_refuses_all_removal(home, tmp_path):
    p = home / "packages/standalone/releases/0.150.0-test-target/codex"
    p.unlink()
    target = tmp_path / "external"
    target.write_bytes(b"outside")
    p.symlink_to(target)
    with pytest.raises(retention.Refused):
        plan(home)
    assert target.read_bytes() == b"outside"


def test_current_escape_and_aliased_home_refuse(home, tmp_path):
    current = home / "packages/standalone/current"
    current.unlink()
    current.symlink_to(tmp_path)
    with pytest.raises(retention.Refused):
        plan(home)
    alias = tmp_path / "alias"
    alias.symlink_to(home)
    with pytest.raises(retention.Refused):
        plan(alias)


@pytest.mark.parametrize("mutation", ["payload", "current", "reader", "layout"])
def test_changed_saved_plan_cannot_delete(home, mutation):
    expected = plan(home)
    readers = lambda: set()
    root = home / "packages/standalone"
    if mutation == "payload":
        (root / "releases/0.150.0-test-target/bin/codex").write_bytes(b"changed")
    elif mutation == "current":
        (root / "current").unlink()
        (root / "current").symlink_to("releases/0.153.0-test-target")
    elif mutation == "reader":
        readers = lambda: {str(root / "releases/0.150.0-test-target/bin/codex")}
    else:
        (root / "releases/0.150.0-test-target/codex-package.json").write_text("{}")
    with pytest.raises(retention.Refused):
        execute(home, expected, readers)
    assert (root / "releases/0.150.0-test-target").exists()


def test_reader_after_atomic_detach_restores_original_package(home):
    expected = plan(home)
    root = home / "packages/standalone/releases"
    def readers():
        detached = list(root.glob(".retiring-*"))
        return {str(detached[0] / "bin/codex")} if detached else set()
    with pytest.raises(retention.Refused, match="gained a live reader"):
        execute(home, expected, readers)
    assert (root / expected["remove"][0]).exists()
    assert not list(root.glob(".retiring-*"))


def test_unknown_reader_visibility_never_deletes(home):
    expected = plan(home)
    def readers():
        raise retention.Refused("unknown process custody")
    with pytest.raises(retention.Refused):
        execute(home, expected, readers)
    assert (home / "packages/standalone/releases" / expected["remove"][0]).exists()


def test_process_executable_maps_and_open_files_are_observed(tmp_path):
    proc = tmp_path / "proc"
    pid = proc / str(os.getpid())
    (pid / "fd").mkdir(parents=True)
    (pid / "exe").symlink_to("/payload/bin/codex")
    (pid / "fd/3").symlink_to("/other/payload")
    (pid / "maps").write_text("0-1 r-xp 0 00:00 1 /mapped/payload\n")
    assert retention.process_paths(proc) == {
        "/payload/bin/codex", "/other/payload", "/mapped/payload"}
    (pid / "maps").unlink()
    with pytest.raises(retention.Refused):
        retention.process_paths(proc)


def test_command_defaults_to_plan_and_requires_matching_saved_plan(home, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(retention, "process_paths", lambda: set())
    args = ["--root", str(home.parents[2]), "--role", "worker"]
    assert retention.main(args) == 0
    expected = json.loads(capsys.readouterr().out)
    saved = tmp_path / "plan.json"
    saved.write_text(json.dumps(expected))
    assert expected["removed"] == []
    assert retention.main([*args, "--execute-plan", str(saved)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["removed"] == expected["plan"]["remove"]


def test_empty_process_namespace_is_unknown(tmp_path):
    with pytest.raises(retention.Refused, match="positive control"):
        retention.process_paths(tmp_path)


def test_unknown_release_refuses(home):
    root = home / "packages/standalone/releases"
    (root / "unexpected-evidence").mkdir()
    with pytest.raises(retention.Refused):
        plan(home)


def test_mixed_platform_refuses(home):
    root = home / "packages/standalone/releases"
    old = root / "0.150.0-test-target"
    new = root / "0.150.0-other-target"
    old.rename(new)
    metadata = json.loads((new / "codex-package.json").read_text())
    metadata["target"] = "other-target"
    (new / "codex-package.json").write_text(json.dumps(metadata))
    with pytest.raises(retention.Refused, match="mixed package"):
        plan(home)


def test_wrong_uid_or_real_current_directory_refuses(home, monkeypatch):
    uid = os.getuid()
    monkeypatch.setattr(retention.os, "getuid", lambda: uid + 1)
    with pytest.raises(retention.Refused, match="unowned"):
        plan(home)
    monkeypatch.setattr(retention.os, "getuid", lambda: uid)
    current = home / "packages/standalone/current"
    current.unlink()
    current.mkdir()
    with pytest.raises(retention.Refused, match="symlink"):
        plan(home)


def test_execution_plan_null_refuses_instead_of_dryrun_success(home, tmp_path):
    saved = tmp_path / "plan.json"
    saved.write_text('{"plan": null}')
    assert retention.main(["--root", str(home.parents[2]), "--role", "worker",
                           "--execute-plan", str(saved)]) == 2


def test_existing_cleanup_lock_refuses(home):
    fd = os.open(home / "packages/standalone", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            plan(home)
    finally:
        os.close(fd)


def test_hardlinked_payload_survives_outside_copy_and_counts_zero(home, tmp_path):
    root = home / "packages/standalone/releases"
    payload = root / "0.150.0-test-target/bin/codex"
    witness = tmp_path / "shared-payload"
    os.link(payload, witness)
    expected = plan(home)
    # Metadata counts are unchanged by linking; only truly releasable blocks
    # contribute to the estimate, and unlink never changes the outside bytes.
    assert expected["releases"]["0.150.0-test-target"]["bytes"] < payload.stat().st_size
    execute(home, expected)
    assert witness.read_bytes() == b"payload" * 1000


@pytest.fixture
def manager_proc(tmp_path):
    proc = tmp_path / "proc"
    current = proc / str(os.getpid())
    manager = proc / str(os.getpid() + 100000)
    for process in (current, manager):
        (process / "fd").mkdir(parents=True)
        (process / "exe").symlink_to("/fixture/executable")
        (process / "maps").write_text("")
        (process / "cwd").symlink_to("/fixture/cwd")
        (process / "environ").write_bytes(b"")
    (manager / "comm").write_bytes(b"systemd\n")
    (manager / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0")
    (manager / "status").write_bytes(b"Name:\tsystemd\nPPid:\t1\n")
    return proc, current, manager


def deny_process_operation(monkeypatch, process, operation, error_number=13):
    from pathlib import Path
    target = process / {"exe-readlink": "exe", "maps-read": "maps", "fd-list": "fd",
                        "fd-readlink": "fd/9", "cwd-readlink": "cwd",
                        "environ-read": "environ"}.get(operation, "")
    method = {"stat": "stat", "maps-read": "read_text", "fd-list": "iterdir",
              "environ-read": "read_bytes"}.get(operation)
    if method:
        original = getattr(Path, method)
        def read(path, *args, **kwargs):
            if path == target:
                raise OSError(error_number, "PRIVATE exception payload", "/PRIVATE/session")
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, method, read)
    else:
        original = os.readlink
        def read(path, *args, **kwargs):
            if Path(path) == target:
                raise OSError(error_number, "PRIVATE exception payload", "/PRIVATE/session")
            return original(path, *args, **kwargs)
        monkeypatch.setattr(os, "readlink", read)


@pytest.mark.parametrize("operation", ["exe-readlink", "maps-read", "fd-list", "fd-readlink"])
def test_exact_user_manager_permission_denial_keeps_readable_paths(manager_proc, monkeypatch, operation):
    proc, current, manager = manager_proc
    (manager / "fd/9").symlink_to("/fixture/denied-fd")
    (manager / "fd/10").symlink_to("/fixture/live-home/session")
    deny_process_operation(monkeypatch, manager, operation)
    paths = retention.process_paths(proc)
    assert "/fixture/executable" in paths  # self remains the positive control
    if operation != "fd-list":
        assert "/fixture/live-home/session" in paths  # no early skip on exe/maps denial


@pytest.mark.parametrize("condition", ["uid", "comm", "cmdline", "parent", "missing", "duplicate-parent"])
def test_user_manager_classifier_requires_all_exact_identity_fields(manager_proc, monkeypatch, condition):
    proc, current, manager = manager_proc
    if condition == "uid":
        monkeypatch.setattr(retention.os, "getuid", lambda: manager.stat().st_uid + 1)
    elif condition == "comm":
        (manager / "comm").write_bytes(b"systemd-helper\n")
    elif condition == "cmdline":
        (manager / "cmdline").write_bytes(b"systemd\0--user\0")
    elif condition == "parent":
        (manager / "status").write_bytes(b"PPid:\t2\n")
    elif condition == "missing":
        (manager / "status").unlink()
    else:
        (manager / "status").write_bytes(b"PPid:\t1\nPPid:\t1\n")
    assert not retention.systemd_user_manager(manager)


@pytest.mark.parametrize("operation", ["stat", "exe-readlink", "maps-read", "fd-list", "fd-readlink"])
def test_unknown_process_permission_denial_refuses_with_sanitized_diagnostic(manager_proc, monkeypatch, operation):
    proc, current, process = manager_proc
    (process / "comm").write_bytes(b"other\n")
    (process / "fd/9").symlink_to("/fixture/denied-fd")
    deny_process_operation(monkeypatch, process, operation)
    with pytest.raises(retention.Refused) as error:
        retention.process_paths(proc)
    assert str(error.value) == (f"live process inspection unavailable: operation={operation} "
                                f"pid={process.name} errno=13")
    assert "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("condition", ["comm", "cmdline", "parent", "missing"])
def test_unreadable_impostor_or_incomplete_identity_still_refuses(manager_proc, monkeypatch, condition):
    proc, current, process = manager_proc
    if condition == "comm":
        (process / "comm").write_bytes(b"other\n")
    elif condition == "cmdline":
        (process / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0--extra\0")
    elif condition == "parent":
        (process / "status").write_bytes(b"PPid:\t2\n")
    else:
        (process / "cmdline").unlink()
    deny_process_operation(monkeypatch, process, "exe-readlink")
    with pytest.raises(retention.Refused, match="operation=exe-readlink"):
        retention.process_paths(proc)


def test_manager_io_error_is_not_a_permission_exception(manager_proc, monkeypatch):
    proc, current, manager = manager_proc
    deny_process_operation(monkeypatch, manager, "exe-readlink", error_number=5)
    with pytest.raises(retention.Refused, match="errno=5"):
        retention.process_paths(proc)


def test_diagnostic_operation_is_a_closed_enum(manager_proc):
    _, _, manager = manager_proc
    def forbidden():
        raise AssertionError("unknown operation must not read")
    with pytest.raises(ValueError, match="^unknown process inspection operation$"):
        retention.process_read(manager, "PRIVATE arbitrary operation", forbidden)


def test_classified_manager_does_not_replace_self_positive_control(manager_proc, monkeypatch):
    import shutil
    proc, current, manager = manager_proc
    shutil.rmtree(current)
    deny_process_operation(monkeypatch, manager, "exe-readlink")
    with pytest.raises(retention.Refused, match="positive control"):
        retention.process_paths(proc)


def test_vanished_process_and_closed_descriptor_keep_existing_semantics(manager_proc, monkeypatch):
    import shutil
    proc, current, process = manager_proc
    original = os.readlink
    def read(path, *args, **kwargs):
        if Path(path) == process / "exe":
            shutil.rmtree(process)
            raise FileNotFoundError()
        if Path(path) == current / "fd/9":
            raise FileNotFoundError()
        return original(path, *args, **kwargs)
    from pathlib import Path
    (current / "fd/9").symlink_to("/closed/fd")
    monkeypatch.setattr(os, "readlink", read)
    assert retention.process_paths(proc) == {"/fixture/executable"}


@pytest.mark.parametrize('operation', ['exe-readlink', 'maps-read', 'fd-list',
                                       'fd-readlink', 'cwd-readlink', 'environ-read'])
def test_protected_pam_child_permission_denial(manager_proc, monkeypatch, operation):
    proc, current, manager = manager_proc
    helper = proc / str(int(manager.name) + 1)
    (helper / 'fd').mkdir(parents=True)
    (helper / 'comm').write_bytes(b'(sd-pam)\n')
    (helper / 'cmdline').write_bytes(b'(sd-pam)\0\0')
    (helper / 'status').write_text(f'PPid:\t{manager.name}\n')
    (helper / 'exe').symlink_to('/fixture/pam')
    (helper / 'maps').write_text('')
    (helper / 'fd/9').symlink_to('/fixture/denied')
    (helper / 'fd/10').symlink_to('/fixture/live-home/session')
    deny_process_operation(monkeypatch, helper, operation)
    assert retention.process_read(helper, operation, lambda: (_ for _ in ()).throw(
        PermissionError(13, 'private'))) is None
    paths = retention.process_paths(proc)
    assert '/fixture/executable' in paths
    if operation != 'fd-list':
        assert '/fixture/live-home/session' in paths
    from shantytown import ephemeral_codex_retention as homes
    root = proc.parent / 'deployment'
    home = root / 'settings/codex/agent-eph-task-abcdef'
    (home / 'sessions').mkdir(parents=True)
    (home / 'sessions/run.jsonl').write_text('session\n')
    (home / 'auth.json').write_text('private')
    assert homes.retire(root, 'eph-task-abcdef', observe=lambda: paths) == 'retired'
    assert not home.exists()
    assert (root / 'history/codex/eph-task-abcdef/sessions/run.jsonl').read_text() == 'session\n'
    assert 'unreaped_trees 0\n' in homes.metrics(root)


@pytest.mark.parametrize('fault', ['comm', 'cmdline', 'parent', 'missing', 'uid', 'io'])
def test_pam_impostor_or_unknown_still_refuses(manager_proc, monkeypatch, fault):
    proc, current, manager = manager_proc
    helper = proc / str(int(manager.name) + 1)
    helper.mkdir()
    (helper / 'comm').write_bytes(b'(sd-pam)\n')
    (helper / 'cmdline').write_bytes(b'(sd-pam)\0')
    (helper / 'status').write_text(f'PPid:\t{manager.name}\n')
    if fault == 'comm':
        (helper / 'comm').write_bytes(b'codex\n')
    elif fault == 'cmdline':
        (helper / 'cmdline').write_bytes(b'(sd-pam)\0--other\0')
    elif fault == 'parent':
        (manager / 'cmdline').write_bytes(b'other\0')
    elif fault == 'missing':
        (helper / 'status').unlink()
    elif fault == 'uid':
        monkeypatch.setattr(retention.os, 'getuid', lambda: helper.stat().st_uid + 1)
    deny_process_operation(monkeypatch, helper, 'exe-readlink', 5 if fault == 'io' else 13)
    with pytest.raises(retention.Refused, match='operation=exe-readlink'):
        retention.process_read(helper, 'exe-readlink', lambda: os.readlink(helper / 'exe'))


@pytest.fixture
def agent_proc(manager_proc):
    proc, current, manager = manager_proc
    agent = proc / str(os.getpid() + 200000)
    (agent / "fd").mkdir(parents=True)
    (agent / "exe").symlink_to("/fixture/agent-executable")
    (agent / "maps").write_text("")
    uid = os.getuid()
    (agent / "comm").write_bytes(b"ssh-agent\n")
    (agent / "cmdline").write_bytes(b"/usr/bin/ssh-agent\0-D\0")
    (agent / "cgroup").write_bytes(retention.SSH_AGENT_UNIT % (uid, uid))
    (agent / "status").write_bytes(f"Name:\tssh-agent\nPPid:\t{manager.name}\n".encode())
    return proc, current, agent


@pytest.mark.parametrize("operation", ["exe-readlink", "maps-read", "fd-list", "fd-readlink"])
def test_exact_ssh_agent_unit_denial_is_not_custody_unknown(agent_proc, monkeypatch, operation):
    """aegis-6av: the non-dumpable stock agent unit must not hold every home."""
    proc, current, agent = agent_proc
    (agent / "fd/9").symlink_to("/fixture/denied-fd")
    deny_process_operation(monkeypatch, agent, operation)
    paths = retention.process_paths(proc)
    assert "/fixture/executable" in paths  # self remains the positive control
    if operation not in ("fd-list", "fd-readlink"):
        assert "/fixture/denied-fd" in paths  # readable holders are still inspected


@pytest.mark.parametrize("condition", ["uid", "comm", "cmdline", "socket-arg", "cgroup",
                                       "parent", "manager", "missing", "duplicate-parent"])
def test_ssh_agent_impostor_or_incomplete_identity_still_refuses(agent_proc, monkeypatch, condition):
    proc, current, agent = agent_proc
    manager = proc / str(os.getpid() + 100000)
    if condition == "uid":
        monkeypatch.setattr(retention.os, "getuid", lambda: agent.stat().st_uid + 1)
    elif condition == "comm":
        (agent / "comm").write_bytes(b"ssh-agentx\n")
    elif condition == "cmdline":
        (agent / "cmdline").write_bytes(b"/home/user/bin/ssh-agent\0-D\0")
    elif condition == "socket-arg":
        (agent / "cmdline").write_bytes(b"/usr/bin/ssh-agent\0-D\0-P\0/home/*\0")
    elif condition == "cgroup":
        (agent / "cgroup").write_bytes(b"0::/user.slice/user-1000.slice/session-3.scope\n")
    elif condition == "parent":
        (agent / "status").write_bytes(b"PPid:\t2\n")
    elif condition == "manager":
        (manager / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--system\0")
    elif condition == "missing":
        (agent / "cgroup").unlink()
    else:
        (agent / "status").write_bytes(f"PPid:\t{manager.name}\nPPid:\t{manager.name}\n".encode())
    deny_process_operation(monkeypatch, agent, "exe-readlink")
    if condition == "uid":
        # Another user's process is outside the same-UID contract: skipped, not trusted.
        assert not retention.systemd_ssh_agent(agent)
        return
    with pytest.raises(retention.Refused) as error:
        retention.process_paths(proc)
    assert f"pid={agent.name}" in str(error.value)
