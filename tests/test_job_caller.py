"""Fleet writes refuse inside a job, and the suite cannot reach the host's fleet.

The first test repeats what happened: a job ran a scratch test, with its own name
removed from the environment and an empty state root, and that test called the
real reaper. The reaper pushed another job's commits to the tree's remote.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from shantytown import (cli, disk, ephemeral as eph, ephemeral_worktrees, event_cleanup,
                        fleet_storage, job_caller, tool_caches, workspace, workspace_preservation)

JOB = "eph-task-abc123"
OTHER = "eph-task-def456"
NOW = 1_800_000_000.0


def _git(*args):
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True)


def _strange_tree(base: Path) -> Path:
    """An ended job's worktree with one unpushed commit, as the fleet keeps it."""
    remote, primary = base / "remote.git", base / "gt" / "app"
    tree = base / "gt" / "app-wt" / OTHER
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    _git("init", "-q", "--bare", "-b", "main", remote)
    _git("init", "-q", "-b", "main", primary)
    _git("-C", primary, *who, "commit", "-q", "--allow-empty", "-m", "first")
    _git("-C", primary, "remote", "add", "origin", remote)
    _git("-C", primary, "push", "-q", "origin", "main")
    _git("-C", primary, "worktree", "add", "-q", "-b", "wt/" + OTHER, tree)
    _git("-C", tree, *who, "commit", "-q", "--allow-empty", "-m", "not pushed")
    return remote


def _reap(state: Path) -> list[str]:
    """What the scratch test did: the real reaper on a state root with no records."""
    state.mkdir()
    return eph.reap(state, pane_alive=lambda pane: False, end=lambda *a: None, now=NOW)


def _branches(remote: Path) -> list[str]:
    return subprocess.run(["git", "-C", remote, "for-each-ref", "--format=%(refname:short)"],
                          check=True, capture_output=True, text=True).stdout.split()


_CHILD = """
import sys
from pathlib import Path
from shantytown.ephemeral import Refused
sys.path.insert(0, sys.argv[1])
from test_job_caller import _reap
try:
    print("REAPED", _reap(Path(sys.argv[2])))
except Refused as why:
    print("REFUSED", why)
"""


def test_a_scratch_test_inside_a_job_cannot_run_the_real_cleanup(tmp_path):
    remote, state = _strange_tree(tmp_path), tmp_path / "state"
    env = dict(os.environ, SHANTY_AGENT=JOB, GT_ROOT=str(tmp_path / "gt"),
               WORKSPACE_ROOT=str(tmp_path / "workspace"),
               PYTHONPATH=str(Path(job_caller.__file__).parent.parent))
    # The shell is the job. The python below it no longer has the name.
    out = subprocess.run(["sh", "-c", 'env -u SHANTY_AGENT "$@"; exit $?', "job",
                          sys.executable, "-c", _CHILD, str(Path(__file__).parent), str(state)],
                         env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert _branches(remote) == ["main"], out.stdout          # nothing was pushed
    assert list(state.iterdir()) == []                         # and nothing was recorded
    if sys.platform.startswith("linux"):
        assert out.stdout.startswith(f"REFUSED {JOB} is a running job"), out.stdout + out.stderr
        assert out.stdout.count("\n") == 1


def test_control_the_same_cleanup_outside_a_job_does_push(
        tmp_path, monkeypatch, _no_host_job_worktree_inventory):
    """Without this the test above could pass because nothing was there to push."""
    remote = _strange_tree(tmp_path)
    monkeypatch.setattr(ephemeral_worktrees, "inventory", _no_host_job_worktree_inventory)
    monkeypatch.setenv("GT_ROOT", str(tmp_path / "gt"))
    _reap(tmp_path / "state")
    assert f"wt/rescue/{OTHER}" in _branches(remote)


# --- who the caller is --------------------------------------------------------

def _proc(tmp_path, *processes):
    """A /proc in which this process comes first and each next row is its parent."""
    pids = [os.getpid(), *range(900_000, 900_000 + len(processes) - 1), 1]
    for pid, parent, (command, environ) in zip(pids, pids[1:], processes):
        folder = tmp_path / "proc" / str(pid)
        folder.mkdir(parents=True)
        (folder / "stat").write_text(f"{pid} ({command}) S {parent} 0 0")
        (folder / "environ").write_bytes(b"\0".join(e.encode() for e in environ))
    return tmp_path / "proc"


JOB_ENV = [f"SHANTY_AGENT={JOB}"]


@pytest.mark.parametrize("environ, processes, want", [
    ({"SHANTY_AGENT": JOB}, [("python", [])], JOB),
    ({}, [("python", []), ("env", []), ("claude", JOB_ENV)], JOB),
    # A test that names a crew member is still a test inside the job.
    ({"SHANTY_AGENT": "boss"}, [("python", []), ("claude", JOB_ENV)], JOB),
    ({}, [("py) x (", []), ("claude", JOB_ENV)], JOB),
    ({"SHANTY_AGENT": "boss"}, [("st", ["SHANTY_AGENT=boss"]), ("claude", ["SHANTY_AGENT=boss"])], None),
    ({}, [("st", ["HOME=/x"]), ("systemd", [])], None),
    # A job's drain may have started the tmux server that later holds the crew.
    ({}, [("st", []), ("bash", []), ("tmux: server", JOB_ENV)], None),
])
def test_the_caller_is_read_from_the_process_and_its_parents(
        tmp_path, _not_inside_a_job, environ, processes, want):
    assert _not_inside_a_job(environ=environ, proc=_proc(tmp_path, *processes)) == want


def test_a_host_without_proc_answers_from_the_environment(tmp_path, _not_inside_a_job):
    assert _not_inside_a_job(environ={}, proc=tmp_path / "none") is None
    assert _not_inside_a_job(environ={"SHANTY_AGENT": JOB}, proc=tmp_path / "none") == JOB


@pytest.fixture
def inside(monkeypatch):
    monkeypatch.setattr(job_caller, "current", lambda **_kw: JOB)


def _record(root, **fields):
    folder = root / "ephemeral"
    folder.mkdir(parents=True, exist_ok=True)
    rec = eph.plan(eph.Request(job="task", item="it-1"), root=root,
                   policy=__import__("shantytown.config", fromlist=["x"]).Ephemeral(max_agents=9),
                   actor="boss", administrator="boss", host=None, now=NOW,
                   role_of=lambda n: "administrator", name=JOB)
    rec.update(fields)
    eph.write(root, rec)


def test_only_a_recorded_result_lets_a_job_end_itself(tmp_path, inside):
    assert job_caller.refusal(tmp_path, "x") and job_caller.refusal(None, "x")
    _record(tmp_path, state="live")
    assert job_caller.refusal(tmp_path, "x")
    # Its report wrote the result; the teardown and the drain it starts are next.
    _record(tmp_path, state="ending", result={"verdict": "done"})
    assert job_caller.refusal(tmp_path, "x") == ""


# --- every fleet write --------------------------------------------------------

def _never(*_a, **_k):
    raise AssertionError("an effect ran before the refusal")


POLICY = types.SimpleNamespace(disk_floor_gb=10 ** 6, scratch_reap="remove")
WRITES = {
    "reap": lambda root: eph.reap(root, pane_alive=_never, end=_never, now=NOW),
    "reap ended": lambda root: eph.reap_ended(root, POLICY, git=_never),
    "teardown": lambda root: eph.teardown(root, OTHER, kill_session=_never),
    "drain": lambda root: eph.kick_drain(root),
    "worktrees": lambda root: ephemeral_worktrees.reap_worktrees(root, pane_alive=_never),
    "cleanup": lambda root: event_cleanup.cleanup(root, OTHER, [root], trigger="sweep",
                                                  run=_never, dry_run=False),
    "rescue": lambda root: workspace_preservation.rescue(root, OTHER, _never),
    "storage": lambda root: fleet_storage.reap(root, root, crew=(), trigger="pressure",
                                               floor_gb=1, dry_run=False),
    "storage event": lambda root: fleet_storage.event(root, POLICY, job_end=True),
    "tool caches": lambda root: tool_caches.sweep(root, POLICY, run=_never),
    "build caches": lambda root: disk.purge_build_caches(root, git=_never, root=root, owner=OTHER),
    "end": lambda root: cli._spawn_end(types.SimpleNamespace(root=root), OTHER, "failed", "", "stopped",
                                       detached=False),
}


@pytest.mark.parametrize("write", WRITES)
def test_a_fleet_write_refuses_before_its_first_effect(tmp_path, inside, monkeypatch, capfd, write):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setattr(eph, "abandoned_launches", lambda root: ["one"])   # the drain has work
    monkeypatch.setattr(eph.subprocess, "Popen", _never)
    try:
        said = str(WRITES[write](root))
    except eph.Refused as why:
        said = str(why)
    said += "".join(capfd.readouterr())
    assert f"{JOB} is a running job and may not " in said
    assert list(root.iterdir()) == []


def test_worktree_removal_refuses_inside_a_job(tmp_path, inside, monkeypatch):
    monkeypatch.setattr(workspace, "worktree_for", lambda repo, agent: tmp_path)
    with pytest.raises(workspace.WorkspaceError, match="running job"):
        workspace.cleanup_worktree(tmp_path, OTHER, remove=_never, holds_work=_never, root=tmp_path)


COMMANDS = [
    ["agent", "spawn", "--reap"], ["agent", "spawn", "--drain"], ["agent", "spawn", "--recruit"],
    ["agent", "spawn", "--stop", OTHER], ["agent", "spawn", "--retry", OTHER],
    ["agent", "spawn", "--pool", "pause"], ["agent", "spawn", "--drain-events", "x.jsonl"],
    ["agent", "spawn", "--ephemeral", "--job", "task", "--item", "it-1"],
    ["agent", "stop", "crewone"], ["agent", "cycle", "crewone", "-r", "x"],
    ["fleet", "tend"], ["fleet", "tend", "--reauth"], ["fleet", "halt", "--clear"],
]


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_st_refuses_a_fleet_write_inside_a_job_with_one_line(tmp_path, inside, monkeypatch, capsys, command):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setattr(cli, "_launch_apart", _never)
    monkeypatch.setattr(cli, "_run_command", _never)
    assert cli.main(["--root", str(root), *command]) == cli.REFUSED
    err = capsys.readouterr().err
    assert err.startswith(f"  refused: {JOB} is a running job and may not ") and err.count("\n") == 1
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_the_timer_and_the_crew_are_not_refused(tmp_path, command):
    a = cli._parse_args(["--root", str(tmp_path), *command])
    assert job_caller.command_refusal(a) == ""


@pytest.mark.parametrize("command", [
    ["agent", "spawn", "--list"], ["agent", "spawn", "--pool", "status"],
    ["agent", "spawn", "--reap", "--dry-run"], ["agent", "spawn", "--report", "--verdict", "done"],
    ["agent", "stop", JOB], ["agent", "cycle", "--self"], ["fleet", "tend", "--status"],
    ["fleet", "halt", "--status"]], ids=" ".join)
def test_a_job_keeps_its_reads_and_its_own_ending(tmp_path, inside, command):
    a = cli._parse_args(["--root", str(tmp_path), *command])
    assert job_caller.command_refusal(a) == ""


# --- the suite itself ---------------------------------------------------------

def test_a_test_that_reaches_the_fleet_fails_even_when_the_error_is_swallowed(tmp_path, _no_real_fleet):
    guard, fleet = _no_real_fleet, tmp_path / "fleet"
    fleet.mkdir()
    guard.storage.add(str(fleet))
    try:
        for touch in (lambda: os.listdir(fleet), lambda: (fleet / "x").write_text("x"),
                      lambda: subprocess.run(["git", "-C", str(fleet), "status"])):
            guard.touched.clear()
            try:
                touch()
            except Exception:  # noqa: BLE001 - what product code does
                pass
            assert guard.touched           # the fixture fails the test on this
        assert os.listdir(tmp_path) == ["fleet"]
    finally:
        guard.storage.discard(str(fleet))
        guard.touched.clear()


def test_what_counts_as_the_hosts_fleet(tmp_path, monkeypatch, _no_real_fleet):
    state = tmp_path / "home" / ".shanty"
    state.mkdir(parents=True)
    guard = type(_no_real_fleet)([state], ["/pool"], ["/gt"], ["/pool/app-wt/me", tmp_path / "home"])
    for path in (state / "crew", "/pool", "/pool/app-wt/other", "/gt/app-wt/me"):
        assert guard.real(path), path
    for path in ("/pool/app-wt/me/tests", "/gt/app/src", "/gt", "/poolside", 3, tmp_path / "home/src"):
        assert not guard.real(path), path

    # A name relative to an open folder is not relative to the working directory.
    monkeypatch.chdir(tmp_path / "home")
    assert guard.problem("open", (".shanty/x", "w", 0)) and guard.problem("os.rmdir", (".shanty", -1))
    assert not guard.problem("open", (".shanty/x", None, 0))
    assert not guard.problem("os.rmdir", (".shanty", 7))
    assert guard.problem("os.symlink", ("x", "/pool/x", -1))
    assert not guard.problem("os.symlink", ("/pool/x", "/tmp/x", -1))

    def command(*argv, cwd="/", **env):
        return guard.problem("subprocess.Popen", (argv[0], list(argv), cwd, env))
    assert command("git", "-C", "/gt/app-wt/x", "status")
    assert command("git", "status", cwd="/pool/app-wt/other")
    assert command("git", "push", "origin", "main")
    assert not command("git", "push", "origin", "main", GIT_ALLOW_PROTOCOL="file")
    home = str(tmp_path / "home")
    assert command("python", "-m", "shantytown.cli", "crew", cwd=home)
    assert not command("python", "-m", "shantytown.cli", "--root", "/tmp/x", "crew", cwd=home)


def test_git_in_the_suite_cannot_reach_a_real_remote(tmp_path):
    _git("init", "-q", tmp_path)
    for url in ("https://git.example.invalid/o/r", "git@git.example.invalid:o/r"):
        out = subprocess.run(["git", "-C", tmp_path, "ls-remote", url], capture_output=True, text=True)
        assert out.returncode and "not allowed" in out.stderr


def test_the_worktree_folders_are_temporary():
    from shantytown.workspace import checkout_roots
    from shantytown.worktree_storage import configured_root
    assert configured_root() is None
    for folder in (*checkout_roots(), Path(os.environ["GT_ROOT"]), Path(os.environ["WORKSPACE_ROOT"])):
        assert folder.is_dir() and not list(folder.iterdir())
        assert "guards-" in str(folder)


def test_a_named_forge_is_never_reached(_no_real_fleet, dead_forge_transport, tmp_path):
    """The exemption for a fetch git answers locally opens no way out: a real
    read fails at once, and a push is still refused by the guard."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for url in ("https://fixture.invalid/a/b", "ssh://git@fixture.invalid/a/b"):
        done = subprocess.run(["git", "-C", str(tmp_path), "ls-remote", url],
                              capture_output=True, text=True, timeout=20)
        assert done.returncode and "resolve host" not in done.stderr
    assert "127.0.0.1" in subprocess.run(
        ["git", "-C", str(tmp_path), "ls-remote", "https://fixture.invalid/a/b"],
        capture_output=True, text=True, timeout=20).stderr
    assert "real remote" in _no_real_fleet.problem(
        "subprocess.Popen", ("git", ["git", "push", "origin", "main"], str(tmp_path), None))
