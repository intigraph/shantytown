"""Fleet writes refuse inside a job, and the suite cannot reach the host's fleet.

The first test repeats what happened: a job ran a scratch test, with its own name
removed from the environment and an empty state root, and that test called the
real reaper. The reaper pushed another job's commits to the tree's remote.
"""
from __future__ import annotations

import argparse
import ast
import functools
import inspect
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from shantytown import (cli, disk, ephemeral as eph, ephemeral_worktrees, event_cleanup,
                        drain_log, fleet_storage, job_caller, queue_wake, tool_caches, workspace, workspace_preservation)
from shantytown.surface import SURFACE

JOB = "eph-task-abc123"
OTHER = "eph-task-def456"
NOW = 1_800_000_000.0


def _git(*args):
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True)


def _strange_tree(base: Path, name=OTHER) -> Path:
    """An ended job's worktree with one unpushed commit, as the fleet keeps it."""
    remote, primary = base / "remote.git", base / "gt" / "app"
    tree = base / "gt" / "app-wt" / name
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    _git("init", "-q", "--bare", "-b", "main", remote)
    _git("init", "-q", "-b", "main", primary)
    _git("-C", primary, *who, "commit", "-q", "--allow-empty", "-m", "first")
    _git("-C", primary, "remote", "add", "origin", remote)
    _git("-C", primary, "push", "-q", "origin", "main")
    _git("-C", primary, "worktree", "add", "-q", "-b", "wt/" + name, tree)
    _git("-C", tree, *who, "commit", "-q", "--allow-empty", "-m", "not pushed")
    return remote


def _reap(state: Path) -> list[str]:
    state.mkdir(exist_ok=True)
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


@pytest.mark.parametrize("recorded", [False, True])
def test_a_scratch_test_inside_a_job_cannot_run_the_real_cleanup(tmp_path, _not_inside_a_job, recorded):
    remote, state = _strange_tree(tmp_path), tmp_path / "state"
    if recorded:
        _record(state, name=OTHER, state=eph.DONE)
    before = {p: p.read_bytes() for p in state.rglob("*") if p.is_file()}
    env = dict(os.environ, SHANTY_AGENT=JOB, GT_ROOT=str(tmp_path / "gt"),
               WORKSPACE_ROOT=str(tmp_path / "workspace"),
               PYTHONPATH=str(Path(job_caller.__file__).parent.parent))
    # The shell is the job. The python below it no longer has the name.
    out = subprocess.run(["sh", "-c", 'env -u SHANTY_AGENT "$@"; exit $?', "job",
                          sys.executable, "-c", _CHILD, str(Path(__file__).parent), str(state)],
                         env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert _branches(remote) == ["main"], out.stdout          # nothing was pushed
    assert state.is_dir()
    assert {p: p.read_bytes() for p in state.rglob("*") if p.is_file()} == before
    if sys.platform.startswith("linux"):
        caller = _not_inside_a_job() or JOB         # a job may run this suite, and it is the outer one
        assert out.stdout.startswith(f"REFUSED {caller} is a running job"), out.stdout + out.stderr
        assert out.stdout.count("\n") == 1


def test_control_the_same_cleanup_outside_a_job_does_push(
        tmp_path, monkeypatch, _no_host_job_worktree_inventory):
    """Without this the test above could pass because nothing was there to push."""
    remote = _strange_tree(tmp_path)
    monkeypatch.setattr(ephemeral_worktrees, "inventory", _no_host_job_worktree_inventory)
    monkeypatch.setenv("GT_ROOT", str(tmp_path / "gt"))
    # Only a recorded job can authorize rescue of an unpushed commit.
    _record(tmp_path / "state", name=OTHER, state=eph.DONE)
    _reap(tmp_path / "state")
    assert f"wt/rescue/{OTHER}" in _branches(remote)


# --- who the caller is --------------------------------------------------------

def _proc(tmp_path, *processes):
    """A /proc in which this process comes first and each next row is its parent.
    An environment of None is one this user may not read."""
    pids = [os.getpid(), *range(900_000, 900_000 + len(processes) - 1), 1]
    for pid, parent, (command, environ) in zip(pids, pids[1:], processes):
        folder = tmp_path / "proc" / str(pid)
        folder.mkdir(parents=True)
        (folder / "stat").write_text(f"{pid} ({command}) S {parent} 0 0")
        if environ is not None:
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
    ({}, [("st", []), ("systemd", JOB_ENV)], None),
    ({}, [("st", []), ("closed", None), ("claude", JOB_ENV)], JOB),
    # The name a script gave itself, in its own process or for its children.
    ({"SHANTY_AGENT": OTHER}, [("python", JOB_ENV), ("claude", JOB_ENV)], JOB),
    ({"SHANTY_AGENT": OTHER}, [("st", [f"SHANTY_AGENT={OTHER}"]), ("bash", [f"SHANTY_AGENT={OTHER}"]),
                               ("claude", JOB_ENV)], JOB),
])
def test_the_caller_is_read_from_the_process_and_its_parents(
        tmp_path, _not_inside_a_job, environ, processes, want):
    assert _not_inside_a_job(environ=environ, proc=_proc(tmp_path, *processes)) == want


def test_a_host_without_proc_answers_from_the_environment(tmp_path, _not_inside_a_job):
    assert _not_inside_a_job(environ={}, proc=tmp_path / "none") is None
    assert _not_inside_a_job(environ={"SHANTY_AGENT": JOB}, proc=tmp_path / "none") == JOB


def test_a_parent_that_cannot_be_read_is_said_once_and_does_not_stop_the_crew(tmp_path, monkeypatch, capsys):
    from shantytown.job_caller import _search
    assert _search(_proc(tmp_path / "ssh", ("st", []), ("sshd", None))) == ([], "900000 (sshd)")
    gone = _proc(tmp_path / "gone", ("st", []), ("bash", []))
    (gone / "900000" / "stat").unlink()
    assert _search(gone) == ([], "900000 (gone)")
    # Nothing to say: the parents are known, or there is no /proc at all.
    timer = _proc(tmp_path / "timer", ("st", []), ("systemd", None), ("systemd", None))
    assert _search(timer) == _search(tmp_path / "none") == ([], "")

    monkeypatch.setattr(job_caller, "_said_unread", False)
    monkeypatch.setattr(job_caller, "unread_parent", lambda: "900000 (sshd)")
    assert job_caller.refusal(tmp_path, "x") == job_caller.refusal(tmp_path, "x") == ""
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "900000 (sshd) could not be read" in err


@pytest.fixture
def inside(monkeypatch):
    monkeypatch.setattr(job_caller, "current", lambda **_kw: JOB)


def _record(root, *, name=JOB, **fields):
    folder = root / "ephemeral"
    folder.mkdir(parents=True, exist_ok=True)
    rec = eph.plan(eph.Request(job="task", item="it-1"), root=root,
                   policy=__import__("shantytown.config", fromlist=["x"]).Ephemeral(max_agents=9),
                   actor="boss", administrator="boss", host=None, now=NOW,
                   role_of=lambda n: "administrator", name=name)
    rec.update(fields)
    eph.write(root, rec)


def test_only_a_recorded_result_lets_a_job_end_itself(tmp_path, inside):
    assert job_caller.refusal(tmp_path, "x") and job_caller.refusal(None, "x")
    _record(tmp_path, state="live")
    assert job_caller.refusal(tmp_path, "x")
    # Its report wrote the result; the teardown and the drain it starts are next.
    _record(tmp_path, state="ending", result={"verdict": "done"})
    assert job_caller.refusal(tmp_path, "x")


@pytest.fixture
def parents(tmp_path, monkeypatch, _not_inside_a_job):
    """The real detection on a made-up process tree: (own name, *names of the parents).
    None is a process without the variable."""
    trees = iter(range(99))

    def use(own, *names):
        if own is None:
            monkeypatch.delenv("SHANTY_AGENT", raising=False)
        else:
            monkeypatch.setenv("SHANTY_AGENT", own)
        proc = _proc(tmp_path / f"tree{next(trees)}", *(
            ("sh", [f"SHANTY_AGENT={name}"] if name else []) for name in (own, *names)), ("tmux: server", []))
        monkeypatch.setattr(job_caller, "current", functools.partial(_not_inside_a_job, proc=proc))
    return use


ENDED = {"state": "ending", "result": {"verdict": "done"}}
PREVIEW = ["agent", "cycle", "crewone", "--self", "-r", "x", "--dry-run"]


@pytest.mark.parametrize("known", [True, False], ids=["recorded", "not in this root"])
@pytest.mark.parametrize("command", [
    PREVIEW, ["agent", "cycle", OTHER, "--self", "-r", "x", "--dry-run"], ["agent", "cycle", "crewone"],
    ["agent", "stop", OTHER], ["agent", "stop", "crewone"], ["agent", "spawn", "--drain"],
    ["agent", "spawn", "--reap"], ["fleet", "halt", "--set"]], ids=" ".join)
def test_the_name_of_a_finished_job_does_not_hide_the_job_that_runs(tmp_path, parents, command, known):
    _record(tmp_path, name=OTHER, **ENDED)
    if known:
        _record(tmp_path, state="live")
    a = cli._parse_args(["--root", str(tmp_path), *command])
    for tree in ([OTHER, JOB], [OTHER, OTHER, JOB, JOB], [OTHER, JOB, OTHER]):
        parents(*tree)
        assert job_caller.command_refusal(a).startswith(f"{JOB} is a running job and may not "), tree
        assert job_caller.refusal(tmp_path, "x")            # and so do the functions


def test_a_finished_job_may_report_tear_down_and_drain(tmp_path, parents, monkeypatch):
    """The whole ordinary ending: the report, then the teardown and the drain it starts.
    test_an_ended_job_is_refused_every_command_but_its_drain has what it may not run."""
    _record(tmp_path, state="live")
    parents(JOB, JOB)

    def refusal(*command):
        return job_caller.command_refusal(cli._parse_args(["--root", str(tmp_path), *command]))
    report = ("agent", "spawn", "--report", "--verdict", "done")
    assert refusal(*report) == "" and refusal("agent", "spawn", "--drain")
    assert job_caller.current(root=tmp_path) == JOB         # so _spawn_end takes its report
    with pytest.raises(eph.Refused, match="running job"):
        eph.teardown(tmp_path, JOB, kill_session=_never)

    _record(tmp_path, **ENDED)
    assert refusal(*report) == refusal("agent", "spawn", "--drain") == ""
    monkeypatch.setattr(eph, "abandoned_launches", lambda root: ["one"])
    monkeypatch.setattr(eph, "_drain_environment", lambda root, source=None: {})
    started, killed = [], []
    with monkeypatch.context() as patch:
        patch.setattr(eph.subprocess, "Popen", lambda argv, **_kw: started.append(argv))
        assert eph.kick_drain(tmp_path, source=JOB) and started[0][-1] == "--drain"
    eph.teardown(tmp_path, JOB, kill_session=killed.append)
    assert killed == [f"st-{JOB}"] and eph.read(tmp_path, JOB)["state"] == eph.DONE


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads the parents from /proc")
def test_a_real_child_with_the_name_of_a_finished_job_is_refused(tmp_path, _not_inside_a_job):
    """The same with real processes: the shell is the running job, st is its child."""
    root = tmp_path / "state"
    _record(root, name=OTHER, **ENDED)
    outer = _not_inside_a_job()

    def says(shell, *command, own=(f"SHANTY_AGENT={OTHER}",)):
        """What st says to this command under this shell. The child runs only the check."""
        code = ("import sys; from shantytown import cli, job_caller; "
                "print(job_caller.command_refusal(cli._parse_args(sys.argv[1:])))")
        return subprocess.run(
            ["sh", "-c", 'env "$@"; exit $?', "sh", *own, sys.executable, "-c", code,
             "--root", str(root), "agent", "spawn", *command],
            env=dict(os.environ, SHANTY_AGENT=shell, PYTHONPATH=str(Path(job_caller.__file__).parent.parent)),
            cwd=tmp_path, check=True, capture_output=True, text=True, timeout=60).stdout.strip()
    assert says(JOB, "--drain").startswith(f"{outer or JOB} is a running job and may not ")
    if outer:                       # a job runs this suite: finished too, as far as this root knows
        _record(root, name=outer, **ENDED)
    assert says(OTHER, "--drain") == says(OTHER, "--drain", own=("-u", "SHANTY_AGENT")) == ""
    for own in ((f"SHANTY_AGENT={OTHER}",), ("-u", "SHANTY_AGENT")):
        assert says(OTHER, "--stop", JOB, own=own).startswith(f"{outer or OTHER} is an ended job and may not ")


# --- every fleet write --------------------------------------------------------

def _never(*_a, **_k):
    raise AssertionError("an effect ran before the refusal")


START_WAITER = queue_wake.start     # a fixture replaces it for every test
START_CYCLE_WAITER = cli._spawn_self_cycle_server
POLICY = types.SimpleNamespace(disk_floor_gb=10 ** 6, scratch_reap="remove")
WRITES = {
    "reap": lambda root: eph.reap(root, pane_alive=_never, end=_never, now=NOW),
    "reap ended": lambda root: eph.reap_ended(root, POLICY, git=_never),
    "teardown": lambda root: eph.teardown(root, OTHER, kill_session=_never),
    "drain": lambda root: eph.kick_drain(root),
    "worktrees": lambda root: ephemeral_worktrees.reap_worktrees(root, pane_alive=_never),
    "cleanup": lambda root: event_cleanup.cleanup(root, OTHER, [root], trigger="sweep",
                                                  run=_never, dry_run=False),
    "rescue": lambda root: workspace_preservation.rescue(root, OTHER, _never, root=root),
    "storage": lambda root: fleet_storage.reap(root, root, crew=(), trigger="pressure",
                                               floor_gb=1, dry_run=False),
    "storage event": lambda root: fleet_storage.event(root, POLICY, job_end=True),
    "tool caches": lambda root: tool_caches.sweep(root, POLICY, run=_never),
    "build caches": lambda root: disk.purge_build_caches(root, git=_never, root=root, owner=OTHER),
    "reap pass": lambda root: cli._spawn_reap(types.SimpleNamespace(root=root)),
    "drain pass": lambda root: cli._spawn_drain(types.SimpleNamespace(root=root, dry_run=False), POLICY),
    "slot released": lambda root: eph.account_slot_released(root),
    "queue waiter": lambda root: START_WAITER(root),
    "end": lambda root: cli._spawn_end(types.SimpleNamespace(root=root), OTHER, "failed", "", "stopped",
                                       detached=False),
}


@pytest.mark.parametrize("write", WRITES)
def test_a_fleet_write_refuses_before_its_first_effect(tmp_path, inside, monkeypatch, capfd, write):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setattr(eph, "abandoned_launches", lambda root: ["one"])   # the drain has work
    monkeypatch.setattr(eph.subprocess, "Popen", _never)
    monkeypatch.setattr(cli, "_spawn_reap_pass", _never)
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


@pytest.mark.parametrize("write", WRITES)
def test_a_result_does_not_authorize_other_writes(tmp_path, parents, monkeypatch, capfd, write):
    _record(tmp_path, **ENDED)
    _record(tmp_path, name=OTHER, state="live")
    parents(None, JOB)
    before = eph.read(tmp_path, OTHER)
    monkeypatch.setattr(eph, "abandoned_launches", lambda root: ["one"])
    monkeypatch.setattr(eph.subprocess, "Popen", _never)
    monkeypatch.setattr(cli, "_spawn_reap_pass", _never)
    try:
        said = str(WRITES[write](tmp_path))
    except eph.Refused as why:
        said = str(why)
    said += "".join(capfd.readouterr())
    assert f"{JOB} is an ended job and may not " in said
    assert eph.read(tmp_path, OTHER) == before


def test_an_ended_job_cannot_kill_or_push_for_another(tmp_path, parents, monkeypatch):
    remote = _strange_tree(tmp_path)
    _record(tmp_path, **ENDED)
    _record(tmp_path, name=OTHER, state="live")
    parents(JOB)
    killed = []
    with pytest.raises(eph.Refused, match="ended job"):
        eph.teardown(tmp_path, OTHER, kill_session=killed.append)
    tree = tmp_path / "gt" / "app-wt" / OTHER
    assert "ended job" in workspace_preservation.rescue(tree, OTHER, event_cleanup.git, root=tmp_path)
    monkeypatch.setattr(cli, "_panes", lambda a: types.SimpleNamespace(kill_session=killed.append))
    with pytest.raises(eph.Refused, match="ended job"):
        cli._spawn_kill_session(cli._panes(None), f"st-{OTHER}", root=tmp_path)
    args = cli._parse_args(["--root", str(tmp_path), "agent", "stop", OTHER])
    assert cli._cmd_stop(args) == cli.REFUSED
    for command in (["stop", OTHER], ["spawn", "--stop", OTHER], ["spawn", "--reap"]):
        assert cli.main(["--root", str(tmp_path), "agent", *command]) == cli.REFUSED
    assert killed == []
    assert _branches(remote) == ["main"]


@pytest.mark.parametrize("start", [
    lambda root: cli.main(["--root", str(root), "agent", "spawn", "--drain"]),
    lambda root: eph.kick_drain(root), lambda root: eph.account_slot_released(root),
    lambda root: START_WAITER(root)], ids=["command", "kick", "slot released", "waiter"])
def test_a_refused_drain_leaves_one_line_in_the_drain_log(tmp_path, inside, monkeypatch, start):
    """A drain runs detached: what it prints goes to the null device."""
    eph.ledger_dir(tmp_path).mkdir()
    monkeypatch.setattr(eph, "abandoned_launches", lambda root: ["one"])
    monkeypatch.setattr(eph.subprocess, "Popen", _never)
    start(tmp_path)
    (line,) = drain_log.path(tmp_path).read_text().splitlines()
    assert f"drain refused: {JOB} is a running job and may not " in line


# --- every st command ---------------------------------------------------------

#: One refused use of each command in job_caller.FLEET_WRITES, at the least.
COMMANDS = [
    ["agent", "spawn", "--requeue", "q-000000000000"],
    ["agent", "spawn", "--reap"], ["agent", "spawn", "--drain"], ["agent", "spawn", "--recruit"],
    ["agent", "spawn", "--stop", OTHER], ["agent", "spawn", "--retry", OTHER],
    ["agent", "spawn", "--pool", "pause"], ["agent", "spawn", "--drain-events", "x.jsonl"],
    ["agent", "spawn", "--release-slot", OTHER], ["agent", "spawn", "--clear-apply", OTHER],
    ["agent", "spawn", "--ephemeral", "--job", "task", "--item", "it-1"],
    ["agent", "stop", "crewone"], ["agent", "cycle", "crewone", "-r", "x"],
    ["agent", "harness", "crewone", "codex", "--now"], ["agent", "account", "crewone", "main", "--now"],
    ["agent", "new", "crewone"], ["fleet", "start"], ["attach", "crewone"], ["attach"],
    ["agent", "answer", "crewone", "1"], ["agent", "input", "crewone", "--clear"],
    ["agent", "input", "crewone", "--dismiss"], ["agent", "failure", "crewone", "--clear"],
    ["work", "hold-feed", "crewone", "--clear"],
    ["fleet", "tend"], ["fleet", "tend", "--reauth"], ["fleet", "tend", "--uninstall"],
    ["fleet", "tend", "--retire", "crewone"], ["fleet", "halt", "--clear"],
    # The handler acts on the first flag; a safe one beside it changes nothing.
    ["fleet", "tend", "--uninstall", "--status"], ["fleet", "tend", "--uninstall", "--directives"],
    ["fleet", "tend", "--retire", "crewone", "--status"], ["fleet", "tend", "--retire", "crewone", "--install"],
    ["fleet", "tend", "--unretire", "crewone", "--directives"],
    # --dry-run admits neither: the first performs a recorded request, and the
    # preview of the second is for the crew, also when the job names itself.
    ["agent", "cycle", "crewone", "--serve-request"],
    ["agent", "cycle", "crewone", "--serve-request", "--dry-run"],
    ["agent", "cycle", "crewone", "--self", "-r", "x", "--dry-run"],
    ["agent", "cycle", JOB, "--self", "-r", "x", "--dry-run"],
    ["fleet", "hold", "gaming", "--set"], ["fleet", "init", "--force"], ["fleet", "watch"],
    *(["fleet", "window", step, "w1"] for step in ("plan", "drain", "clear", "release", "abort")),
    ["fleet", "reclaim-builds", "--item", "it-1", "--reason", "x", "--apply"],
    ["repo", "worktree", "app", "crewone", "--gc"], ["ops", "hooks", "unregister", "x"],
    ["work", "jobs", "run", "x"],
]


#: The same with the name of the job that calls. A running job may do these to itself.
OWN = [["agent", "stop", JOB], ["agent", "cycle", JOB, "-r", "x"], ["agent", "cycle", JOB, "--self", "-r", "x"],
       ["agent", "cycle", JOB, "--serve-request"], ["agent", "answer", JOB, "1"],
       ["agent", "input", JOB, "--clear"], ["agent", "input", JOB, "--dismiss"],
       ["agent", "spawn", "--stop", JOB], ["agent", "spawn", "--retry", JOB],
       ["agent", "spawn", "--release-slot", JOB]]
DRAIN = ["agent", "spawn", "--drain"]
#: (own name, *names of the parents) of a process that an ended job left behind.
LEFT_BEHIND = {"with its name": (JOB, JOB), "unnamed, with a marked grandparent": (None, None, JOB),
               "with a crew name": ("crewone", JOB)}


@pytest.mark.parametrize("own", [None, "crewone"], ids=["reparented without a name", "crew"])
def test_no_job_is_detected_after_the_last_marked_parent_exits(tmp_path, parents, own):
    _record(tmp_path, **ENDED)
    parents(own, None)
    assert job_caller.current(root=tmp_path) is None
    args = cli._parse_args(["--root", str(tmp_path), "agent", "spawn", "--reap"])
    assert job_caller.command_refusal(args) == ""


@pytest.mark.parametrize("tree", LEFT_BEHIND.values(), ids=LEFT_BEHIND)
@pytest.mark.parametrize("command", [c for c in COMMANDS if c != DRAIN] + OWN, ids=" ".join)
def test_an_ended_job_is_refused_every_command_but_its_drain(
        tmp_path, parents, monkeypatch, capsys, command, tree):
    """Every form of `st agent spawn` was admitted, so a shell that a job left behind
    could stop, retry or start other jobs. Asked of st itself, with the real detection."""
    _record(tmp_path, **ENDED)
    parents(*tree)
    monkeypatch.setattr(cli, "_launch_apart", _never)
    monkeypatch.setattr(cli, "_run_command", _never)
    assert cli.main(["--root", str(tmp_path), *command]) == cli.REFUSED
    err = capsys.readouterr().err
    assert err.startswith(f"  refused: {JOB} is an ended job and may not ") and err.count("\n") == 1


@pytest.mark.parametrize("tree", LEFT_BEHIND.values(), ids=LEFT_BEHIND)
def test_an_ended_job_may_drain(tmp_path, parents, monkeypatch, tree):
    """Without this the test above could pass because everything is refused."""
    _record(tmp_path, **ENDED)
    parents(*tree)
    ran = []
    monkeypatch.setattr(cli, "_run_command", lambda a: ran.append(a.drain) or cli.OK)
    assert cli.main(["--root", str(tmp_path), *DRAIN]) == cli.OK and ran == [True]


def test_the_ended_job_is_asked_about_every_refused_spawn_mode():
    def modes(commands):
        return {mode for command in commands if command[:2] == ["agent", "spawn"]
                for mode in job_caller.SPAWN_REFUSED if "--" + mode.replace("_", "-") in command}
    assert modes(COMMANDS) == set(job_caller.SPAWN_REFUSED)


def _leaves(parser, path=()):
    """Every command the parser takes, without its group: `window drain`, `stop`."""
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if path and not any(a.required for a in subs):
        yield " ".join(path)
    for action in subs:
        for name, child in action.choices.items():
            group = not path and SURFACE.get(name)
            yield from _leaves(child, () if group else (*path, name))


def _unanswered(leaves) -> set:
    known = set(job_caller.FLEET_WRITES).union(*job_caller.NOT_FLEET_WRITES.values())
    return set(leaves) - known


def test_every_command_says_whether_it_can_act_on_another_agents_work():
    """`st agent harness X Y --now` stopped other agents because nobody had asked."""
    leaves = set(_leaves(cli.build_parser()))
    assert {"harness", "window drain", "hooks unregister", "crew", "jobs", "jobs run"} <= leaves
    assert _unanswered(leaves) == set(), "add the command to a table in job_caller.py"
    assert _unanswered({*leaves, "obliterate"}) == {"obliterate"}       # a new command fails
    harmless = [name for names in job_caller.NOT_FLEET_WRITES.values() for name in names]
    assert len(harmless) == len(set(harmless)) and not set(harmless) & set(job_caller.FLEET_WRITES)
    assert leaves == {*harmless, *job_caller.FLEET_WRITES}              # and none left behind


def test_every_spawn_mode_says_whether_a_job_may_run_it():
    modes = cli._spawn_parser_of(cli.build_parser())._mutually_exclusive_groups[0]
    assert {a.dest for a in modes._group_actions} == {*job_caller.SPAWN_REFUSED, *job_caller.SPAWN_ALLOWED}
    assert not set(job_caller.SPAWN_REFUSED) & set(job_caller.SPAWN_ALLOWED)


def test_every_command_in_the_table_is_shown_refusing(tmp_path, inside):
    shown = set()
    for command in COMMANDS:
        a = cli._parse_args(["--root", str(tmp_path), *command])
        step = getattr(a, job_caller._SUBCOMMAND.get(a.cmd, ""), None)
        assert job_caller.command_refusal(a), command
        shown.add(f"{a.cmd} {step}" if step else a.cmd)
    assert shown == set(job_caller.FLEET_WRITES)


#: What stops, starts or removes something, as cli.py names it.
EFFECTS = {"kill_session", "respawn", "teardown", "cleanup_worktree", "_window_systemctl", "_launch",
           "kick_drain", "account_slot_released"}


def _reaching(source: str) -> set:
    """The commands whose branch in _run_command leads to one of EFFECTS."""
    def names(nodes):
        return {n.id if isinstance(n, ast.Name) else n.attr for node in nodes for n in ast.walk(node)
                if isinstance(n, (ast.Name, ast.Attribute))}
    functions = {f.name: f for f in ast.parse(source).body if isinstance(f, ast.FunctionDef)}
    uses = {name: names([f]) for name, f in functions.items()}

    def reaches(found):
        seen = set()
        while new := found - seen:
            if found & EFFECTS:
                return True
            seen |= new
            # _run_command itself is one command calling any other: `jobs run`.
            found = found.union(*(uses[n] for n in new if n in uses))
        return False
    return {branch.test.comparators[0].value for branch in functions["_run_command"].body
            if isinstance(branch, ast.If) and isinstance(branch.test, ast.Compare)
            and isinstance(branch.test.comparators[0], ast.Constant) and reaches(names(branch.body))}


def test_no_command_called_harmless_leads_to_a_stop_or_a_start():
    source = inspect.getsource(cli)
    checked = {name.split()[0] for name in job_caller.FLEET_WRITES}
    found = _reaching(source)
    assert {"harness", "stop", "window", "worktree"} <= found
    assert found - checked == {"haul"}                  # which ends the job that calls it
    # A command that gains such a call is found.
    changed = source.replace("def _cmd_log(a) -> int:\n", "def _cmd_log(a) -> int:\n    _launch(a)\n", 1)
    assert changed != source and "log" in _reaching(changed) - checked


def test_a_job_cannot_restart_another_agent_through_its_harness(
        tmp_path, inside, monkeypatch, capsys, harness_home):
    from shantytown.protocols import Agent
    login = harness_home.parent / ".codex/auth.json"
    login.parent.mkdir()
    login.write_text('{"OPENAI_API_KEY":"fixture"}')
    crew = cli.FilesRegistry(tmp_path / "crew")
    crew.set(Agent(name="crewone", role="worker", pane="st-crewone", harness="claude"))
    card = (tmp_path / "crew" / "crewone.json").read_bytes()
    killed = []
    panes = types.SimpleNamespace(kill_session=killed.append, exists=lambda pane: True)
    monkeypatch.setattr(cli, "_panes", lambda a: panes)
    monkeypatch.setattr(cli, "_runtime", lambda *a: None)
    restarts = []

    def launch(args, updated, panes, runtime, *, reuse_session):
        assert reuse_session and not killed
        assert (tmp_path / "crew" / "crewone.json").read_bytes() == card
        command, selected = args._switch_launch
        assert Path(selected) == tmp_path / "settings/codex/worker/config.toml"
        assert f"CODEX_HOME={Path(selected).parent}" in command
        args._commit_harness_switch()
        restarts.append(updated.pane)
        return cli.OK

    monkeypatch.setattr(cli, "_launch", launch)
    monkeypatch.setattr(cli, "_harness_lane_held", lambda *args: False)
    command = ["--root", str(tmp_path), "--registry", "files", "agent", "harness", "crewone", "codex",
               "--model", "gpt-5", "--now", "--force"]
    assert cli.main(command) == cli.REFUSED
    assert not restarts and not killed and (tmp_path / "crew" / "crewone.json").read_bytes() == card
    assert f"{JOB} is a running job and may not restart an agent" in capsys.readouterr().err
    monkeypatch.setattr(job_caller, "current", lambda **_kw: None)      # the crew still can
    assert cli.main(command) == cli.OK
    assert restarts == ["st-crewone"] and not killed
    assert crew.get("crewone").harness == "codex"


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
    ["agent", "cycle", JOB, "--serve-request"], ["agent", "cycle", "crewone", "-r", "x", "--dry-run"],
    ["fleet", "tend", "--directives"], ["fleet", "tend", "--dry-run"],
    ["fleet", "tend", "--uninstall", "--dry-run"], ["fleet", "tend", "--retire", "crewone", "--dry-run"],
    ["fleet", "halt", "--status"], ["fleet", "tend", "--install"], ["fleet", "hold", "gaming"],
    ["agent", "harness", "crewone"], ["agent", "harness", "crewone", "codex", "--now", "--dry-run"],
    ["attach", "crewone", "--no-start"], ["agent", "input", "crewone"], ["fleet", "watch", "--no-repair"],
    ["repo", "worktree", "app"], ["fleet", "reclaim-builds", "--item", "it-1", "--reason", "x"],
    ["work", "jobs", "run", "x", "--dry-run"], ["ops", "hooks", "register", "x"]], ids=" ".join)
def test_a_job_keeps_its_reads_and_its_own_ending(tmp_path, inside, command):
    a = cli._parse_args(["--root", str(tmp_path), *command])
    assert job_caller.command_refusal(a) == ""


def test_every_tend_flag_says_whether_it_writes():
    """--uninstall with --status ran the uninstaller: only the safe flag was looked at."""
    (tend,) = (action.choices["tend"] for group in cli.build_parser()._actions
               if isinstance(group, argparse._SubParsersAction)
               for action in group.choices["fleet"]._actions if isinstance(action, argparse._SubParsersAction))
    changes_how = {"help", "force", "interval", "target", "dry_run"}    # and starts nothing alone
    assert {a.dest for a in tend._actions} == {
        *job_caller.TEND_REFUSED, *job_caller.TEND_ALLOWED, *changes_how}


@pytest.mark.parametrize("command", [
    ["fleet", "tend", "--uninstall", "--status"], ["fleet", "tend", "--retire", "crewone", "--status"]],
    ids=" ".join)
def test_a_safe_tend_flag_does_not_carry_a_write_past_the_check(tmp_path, inside, monkeypatch, capsys, command):
    from shantytown.protocols import Agent
    crew = cli.FilesRegistry(tmp_path / "crew")
    crew.set(Agent(name="crewone", role="worker", pane="st-crewone", harness="claude"))
    card = (tmp_path / "crew" / "crewone.json").read_bytes()
    removed = []
    for name in ("uninstall", "uninstall_launchd"):
        monkeypatch.setattr(cli.sup_mod, name, lambda **_kw: removed.append(1) or (True, "removed"))
    monkeypatch.setattr(cli, "_tracker_rows", lambda tracker: [])
    command = ["--root", str(tmp_path), "--registry", "files", *command]
    assert cli.main(command) == cli.REFUSED
    assert not removed and (tmp_path / "crew" / "crewone.json").read_bytes() == card
    assert f"{JOB} is a running job and may not " in capsys.readouterr().err
    monkeypatch.setattr(job_caller, "current", lambda **_kw: None)      # the crew still can
    assert cli.main(command) == cli.OK
    assert removed or (tmp_path / "crew" / "crewone.json").read_bytes() != card


@pytest.mark.parametrize("mode, caller", [
    (["--serve-request"], JOB), (["--serve-request"], None), (["--self", "-r", "x"], JOB)])
def test_a_refused_dry_run_never_serves_or_records_a_cycle(tmp_path, monkeypatch, capsys, mode, caller):
    """The waiter served another agent's request with dry_run False, whatever was asked."""
    monkeypatch.setattr(job_caller, "current", lambda **_kw: caller)
    requests = cli.cycle_mod.Requests(tmp_path)
    requests.request("crewone", "their checkpoint")
    before = requests.path.read_bytes()
    monkeypatch.setattr(cli, "_serve_own_request", _never)
    monkeypatch.setattr(cli, "_serve_cycle_request", _never)
    monkeypatch.setattr(cli, "_spawn_self_cycle_server", _never)
    assert cli.main(["--root", str(tmp_path), "--registry", "files", "agent", "cycle", "crewone",
                     *mode, "--dry-run"]) == cli.REFUSED
    said = capsys.readouterr().err
    assert (f"{JOB} is a running job and may not cycle another agent" if caller else "--dry-run") in said
    assert requests.path.read_bytes() == before


@pytest.fixture
def crew_request(tmp_path, monkeypatch):
    """`cycle crewone --self` outside a job, as a call that takes more arguments."""
    from shantytown.protocols import Agent
    monkeypatch.setattr(job_caller, "current", lambda **_kw: None)
    cli.FilesRegistry(tmp_path / "crew").set(
        Agent(name="crewone", role="worker", pane="st-crewone", harness="claude"))
    monkeypatch.setattr(cli, "_tracker", lambda a: types.SimpleNamespace(get=lambda item: {}))
    monkeypatch.setattr(cli, "_cycle_anchor_bead", lambda a, agent: "")
    waiters = []
    monkeypatch.setattr(cli, "_spawn_self_cycle_server", lambda a, agent: waiters.append(agent) or "log")
    notes = tmp_path / "notes.md"
    notes.write_text("next: run the tests\n")

    def run(*more):
        return cli.main(["--root", str(tmp_path), "--registry", "files", "agent", "cycle", "crewone",
                         "--self", "--checkpoint-file", str(notes),
                         "--no-graph-context", "a test has no graph", *more])
    return run, cli.cycle_mod.Requests(tmp_path), waiters


def test_a_previewed_self_cycle_records_no_request(crew_request, capsys):
    run, requests, _ = crew_request
    assert run("--dry-run") == cli.OK
    assert "would: request a cycle for crewone" in capsys.readouterr().out
    assert not requests.path.exists()
    assert run() == cli.OK and "crewone" in requests.pending()      # the same call without the flag


def test_a_previewed_self_cycle_marks_nothing(tmp_path, crew_request):
    """Neither the request that waits already, nor any other file of the state folder."""
    def files():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    run, requests, _ = crew_request
    requests.request("crewone", "an earlier checkpoint")
    before = files()
    assert run("--dry-run") == cli.OK and files() == before
    assert run() == cli.OK and files() != before


def test_a_previewed_self_cycle_starts_no_waiter(crew_request):
    run, _, waiters = crew_request
    assert run("--dry-run") == cli.OK and waiters == []
    assert run() == cli.OK and waiters == ["crewone"]


def test_a_previewed_self_cycle_sends_no_message(crew_request, monkeypatch):
    """The checkpoint goes to the work item as a comment, before the request."""
    from shantytown import br
    run, _, _ = crew_request
    sent = []
    monkeypatch.setattr(cli, "_backend", lambda *_a: "br")
    monkeypatch.setattr(cli, "_cycle_anchor_bead", lambda a, agent: "it-1")
    monkeypatch.setattr(br, "append_comment", lambda tracker, item, body: sent.append(item))
    assert run("--dry-run") == cli.OK and sent == []
    assert run() == cli.OK and sent == ["it-1"]


def test_a_previewed_self_cycle_starts_no_process(crew_request, monkeypatch):
    """Any program, so also tmux or ssh with a message for another agent."""
    run, _, _ = crew_request
    started = []

    def popen(argv, *_a, **_kw):
        started.append([str(arg) for arg in argv])
        raise OSError("this test starts no process")
    monkeypatch.setattr(cli, "_spawn_self_cycle_server", START_CYCLE_WAITER)
    monkeypatch.setattr("shantytown.runtime._hook_interpreter", lambda: sys.executable)
    monkeypatch.setenv(cli.SELF_SERVE_ENV, "1")
    monkeypatch.setattr(subprocess, "Popen", popen)
    assert run("--dry-run") == cli.OK and started == []
    assert run() == cli.OK and started[-1][-1] == "--serve-request"


@pytest.mark.parametrize("mode", ["--self", "--serve-request", "--cancel"])
def test_a_cycle_that_names_nobody_is_of_the_agent_in_the_environment(tmp_path, inside, monkeypatch, mode):
    """A scratch test sets SHANTY_AGENT to a crew member; the handler then acts on that one."""
    a = cli._parse_args(["--root", str(tmp_path), "agent", "cycle", mode])
    monkeypatch.setenv("SHANTY_AGENT", "crewone")
    assert "may not cycle another agent" in job_caller.command_refusal(a)
    monkeypatch.setenv("SHANTY_AGENT", JOB)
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


def test_a_link_cannot_hide_a_protected_target(tmp_path, _no_real_fleet):
    target, link = tmp_path / "protected", tmp_path / "alias"
    target.mkdir()
    link.symlink_to(target, target_is_directory=True)
    guard = _no_real_fleet
    guard.storage.add(str(target))
    try:
        with pytest.raises(AssertionError, match="real fleet"):
            (link / "new").write_text("unexpected")
        assert guard.touched
    finally:
        guard.storage.remove(str(target))
        guard.touched.clear()
    assert not (target / "new").exists()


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
    assert command("git", "push", "origin", "main", GIT_ALLOW_PROTOCOL="file:ssh", GIT_SSH_COMMAND="ssh")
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


@pytest.mark.parametrize("operation", ["cleanup", "rescue"])
@pytest.mark.parametrize("target", ["foreign", "link", "redirected", "unrecorded", "unreadable"])
def test_ended_job_must_own_every_tree(tmp_path, parents, operation, target):
    remote = _strange_tree(tmp_path)
    foreign = tmp_path / "gt" / "app-wt" / OTHER
    own = foreign.with_name(JOB)
    _git("-C", foreign, "worktree", "add", "-q", "--detach", own, "main")
    _record(tmp_path, name=OTHER, state="live", workspace=str(foreign))
    _record(tmp_path, **ENDED, workspace=None if target == "unrecorded" else str(own))
    if target == "unreadable":
        eph._path(tmp_path, JOB).write_text("{")
    if target == "redirected":
        recorded = own
        own = recorded.with_name("original")
        _git("-C", foreign, "worktree", "move", recorded, own)
        recorded.symlink_to(foreign)
    tree = foreign
    if target == "link":
        tree = tmp_path / "link"
        tree.symlink_to(foreign)
    parents(JOB)
    if operation == "cleanup":
        targets = [tree] if target == "redirected" else [own, tree]
        rows = event_cleanup.cleanup(tmp_path, JOB, iter(targets), trigger="end",
                                     busy=lambda p: False, dry_run=False)
        assert not (tmp_path / "cleanup").exists()
        assert "refused" in rows[0]["reason"]
    else:
        assert "refused" in workspace_preservation.rescue(tree, JOB, event_cleanup.git, root=tmp_path)
    if target == "redirected":
        assert recorded.readlink() == foreign
    assert own.is_dir() and foreign.is_dir()
    assert _branches(remote) == ["main"]


@pytest.mark.parametrize("linked_root", [False, True])
def test_ended_job_can_rescue_and_clean_recorded_trees(tmp_path, parents, linked_root):
    remote = _strange_tree(tmp_path, JOB)
    tree = tmp_path / "gt" / "app-wt" / JOB
    clean = tree.with_name("additional")
    _git("-C", tree, "worktree", "add", "-q", "--detach", clean, "main")
    if linked_root:
        root = tmp_path / "linked-root"
        root.symlink_to(tree.parent)
        tree, clean = root / tree.name, root / clean.name
    _record(tmp_path, **ENDED, workspace=str(tree), worktrees=[{"workspace": str(clean)}])
    parents(JOB)
    assert workspace_preservation.rescue(tree, JOB, event_cleanup.git, root=tmp_path) == "rescued"
    assert _branches(remote) == ["main", "wt/rescue/" + JOB]
    # Cleanup requires the physical path even when the ledger uses a linked root.
    event_cleanup.cleanup(tmp_path, JOB, [clean.resolve()], trigger="end", busy=lambda p: False, dry_run=False)
    assert not clean.exists()


def test_queue_drain_matches_resolved_root(tmp_path, parents):
    _record(tmp_path, **ENDED)
    _record(tmp_path / "other", **ENDED)
    parents(JOB)
    with job_caller.queue_drain(str(tmp_path)):
        assert not job_caller.refusal(tmp_path, "drain")
        assert job_caller.refusal(tmp_path / "other", "drain")
