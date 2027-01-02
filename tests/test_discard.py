"""One job's many small files must not hold a fleet pass.

A pass once stood still for 12 minutes while it deleted one ended job's files, and
restarted no crashed crew session meanwhile. The folder now leaves its place in one
rename, and its files go later, in bounded time, over as many passes as it takes."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
import types

import pytest

from shantytown import cli, config, discard, event_cleanup, job_tmp
from shantytown import ephemeral as eph
from shantytown.tmux import NullPanes

NOW = 1_800_000_000.0


class Killed(BaseException):
    """The process ends here; no handler of the code under test runs on purpose."""


def fill(folder, files=30):
    for i in range(files):
        sub = folder / f"d{i % 3}"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / f"f{i}").write_text("x")
    return folder


def left(root):
    """Files still on disk of every discarded folder that has a receipt."""
    count = 0
    for receipt in (root / "cleanup" / "discards").glob("*.json"):
        path = Path(json.loads(receipt.read_text())["path"])
        count += sum(len(files) for _d, _s, files in os.walk(path))
    return count


def receipts(root):
    return sorted((root / "cleanup" / "discards").glob("*"))


@pytest.fixture
def disk(monkeypatch):
    """A disk where each deleted file costs one second of the code's own clock."""
    state = types.SimpleNamespace(now=0.0, deleted=[], cost=1.0, die_at=None)
    real = os.unlink

    def unlink(name, *, dir_fd=None):
        if state.die_at is not None and len(state.deleted) >= state.die_at:
            raise Killed
        real(name, dir_fd=dir_fd)
        state.deleted.append(name)
        state.now += state.cost
    monkeypatch.setattr(discard, "time", types.SimpleNamespace(
        monotonic=lambda: state.now, time=time.time))
    monkeypatch.setattr(discard, "os", types.SimpleNamespace(**{**vars(os), "unlink": unlink}))
    return state


def test_a_folder_leaves_at_once_and_its_files_go_without_following_links(tmp_path):
    outside = fill(tmp_path / "outside", 3)
    job = fill(tmp_path / "job")
    (job / "link").symlink_to(outside)
    (job / "d0" / "file-link").symlink_to(outside / "d0" / "f0")
    (job / "read-only").mkdir()
    (job / "read-only" / "module").write_text("x")
    (job / "read-only").chmod(0o555)
    dest = discard.aside(tmp_path, job, owner="a")
    assert not job.exists() and dest.parent == job.parent and dest.name.startswith(discard.PREFIX)
    job.mkdir()                                             # the place is free again
    (line,) = discard.drain(tmp_path)
    assert line.startswith(f"a: files of {job} deleted")
    assert not dest.exists() and receipts(tmp_path) == []
    assert job.is_dir() and sorted(p.name for p in outside.rglob("f*")) == ["f0", "f1", "f2"]


def test_several_slow_jobs_take_several_bounded_passes(tmp_path, disk):
    for name in "abc":
        discard.aside(tmp_path, fill(tmp_path / name), owner=name)
        time.sleep(0.002)                                   # oldest first needs an order
    remaining = [left(tmp_path)]
    while receipts(tmp_path):
        start = disk.now
        lines = discard.drain(tmp_path, deadline=disk.now + 20)
        assert disk.now - start <= 20
        remaining.append(left(tmp_path))
        if len(remaining) == 2:
            assert "a: files of" in lines[0] and "a later pass goes on" in lines[0]
            assert lines[1] == "2 discarded folder(s) left to a later pass"
    assert remaining == [90, 70, 50, 30, 10, 0]


def test_a_process_killed_half_way_leaves_the_rest_to_the_next_one(tmp_path, disk):
    dest = discard.aside(tmp_path, fill(tmp_path / "job"), owner="a")
    disk.die_at = 7
    with pytest.raises(Killed):
        discard.drain(tmp_path)
    assert dest.is_dir() and left(tmp_path) == 23
    disk.die_at = None
    assert "deleted" in discard.drain(tmp_path)[0]
    assert not dest.exists() and receipts(tmp_path) == []


@pytest.mark.parametrize("step", ["receipt", "folder"])
def test_a_process_killed_before_the_rename_keeps_the_folder(tmp_path, monkeypatch, step):
    job, real = fill(tmp_path / "job"), os.rename

    def rename(source, dest):
        if (Path(source) == job) == (step == "folder"):
            raise Killed
        real(source, dest)
    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        with pytest.raises(Killed):
            discard.aside(tmp_path, job, owner="a")
    (named,) = receipts(tmp_path)
    assert discard.drain(tmp_path) == []
    assert len(list(job.rglob("f*"))) == 30                 # still the teardown's to judge
    if step == "receipt":
        os.utime(named, (0, 0))                             # nothing was moved; it only ages out
        discard.drain(tmp_path)
        fill(tmp_path / "other")
        discard.aside(tmp_path, tmp_path / "other", owner="b")
        discard.drain(tmp_path)
    assert receipts(tmp_path) == []


def test_a_refused_rename_keeps_the_folder_and_no_receipt(tmp_path):
    job = fill(tmp_path / "job")
    with pytest.raises(OSError):
        discard.aside(tmp_path, job, owner="a", beside=tmp_path / "missing")
    assert job.is_dir() and receipts(tmp_path) == []


def test_a_folder_swapped_at_the_last_moment_goes_back(tmp_path, monkeypatch):
    job, real = fill(tmp_path / "job"), os.rename

    def rename(source, dest):
        if Path(source) == job and job.exists() and not (tmp_path / "moved").exists():
            real(job, tmp_path / "moved")
            fill(job, 3)                                    # somebody else's new folder
        real(source, dest)
    monkeypatch.setattr(os, "rename", rename)
    with pytest.raises(ValueError, match="changed"):
        discard.aside(tmp_path, job, owner="a")
    assert len(list(job.rglob("f*"))) == 3 and receipts(tmp_path) == []


@pytest.mark.parametrize("kind", ["file", "link", "identity", "mount"])
def test_only_the_judged_folder_leaves(tmp_path, monkeypatch, kind):
    job, identity = tmp_path / "job", None
    if kind == "file":
        job.write_text("x")
    elif kind == "link":
        job.symlink_to(fill(tmp_path / "target"))
    else:
        fill(job)
        identity = (0, 0) if kind == "identity" else None
    if kind == "mount":
        table = tmp_path / "mountinfo"
        table.write_text(f"1 1 0:1 / {job}/d1 rw - ext4 /dev/x rw\n")
        monkeypatch.setattr(job_tmp, "_MOUNTINFO", table)
    with pytest.raises(ValueError):
        discard.aside(tmp_path, job, owner="a", identity=identity)
    assert os.path.lexists(job) and receipts(tmp_path) == []


@pytest.mark.parametrize("bad", ["truncated", "list", "no-path", "foreign", "relative", "replaced", "link"])
def test_a_receipt_that_proves_nothing_deletes_nothing_and_stops_nobody(tmp_path, bad):
    victim = fill(tmp_path / "victim")
    dest = discard.aside(tmp_path, fill(tmp_path / "job"), owner="a")
    good = discard.aside(tmp_path, fill(tmp_path / "other"), owner="b")
    receipt = next(r for r in receipts(tmp_path) if r.stem in dest.name)
    row = json.loads(receipt.read_text())
    if bad == "replaced":
        dest.rename(tmp_path / "elsewhere")
        fill(dest)
    elif bad == "link":
        dest.rename(tmp_path / "elsewhere")
        dest.symlink_to(victim)
    receipt.write_text({
        "truncated": receipt.read_text()[:40], "list": "[]",
        "no-path": json.dumps({k: v for k, v in row.items() if k != "path"}),
        "foreign": json.dumps(dict(row, path=str(victim), identity=[
            victim.stat().st_dev, victim.stat().st_ino])),
        "relative": json.dumps(dict(row, path=dest.name)),
    }.get(bad, json.dumps(row)))
    lines = discard.drain(tmp_path)
    assert any("discarded folder kept" in line and str(receipt) in line for line in lines)
    assert receipt.exists() and len(list(victim.rglob("f*"))) == 30
    assert not good.exists() and any(line.startswith("b: files of") for line in lines)


def test_a_folder_another_process_deletes_is_left_to_it(tmp_path):
    dest = discard.aside(tmp_path, fill(tmp_path / "job"), owner="a")
    (receipt,) = receipts(tmp_path)
    with receipt.open() as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert discard.drain(tmp_path) == []
        assert left(tmp_path) == 30
    discard.drain(tmp_path)
    assert not dest.exists()


def test_a_file_that_cannot_go_does_not_save_the_others(tmp_path, monkeypatch):
    dest = discard.aside(tmp_path, fill(tmp_path / "job"), owner="a")
    real = os.unlink

    def unlink(name, *, dir_fd=None):
        if name == "f4":
            raise PermissionError(1, "not permitted")
        real(name, dir_fd=dir_fd)
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        (line,) = discard.drain(tmp_path)
    assert "kept" in line and [p.name for p in dest.rglob("f*")] == ["f4"]
    discard.drain(tmp_path)
    assert not dest.exists()


def test_a_running_job_deletes_nobodys_files(tmp_path, monkeypatch):
    from shantytown import job_caller
    discard.aside(tmp_path, fill(tmp_path / "job"), owner="a")
    monkeypatch.setattr(job_caller, "current", lambda **_kw: "eph-task-abc123")
    with pytest.raises(eph.Refused):
        discard.drain(tmp_path)
    assert "not deleted" in discard.finish(tmp_path, "a")[0]    # a teardown never fails on it
    assert left(tmp_path) == 30


def test_the_storage_inventory_leaves_discarded_folders_alone(tmp_path):
    from shantytown import fleet_storage
    container = tmp_path / "worktrees" / "repo-wt"
    for name in ("eph-task-abc123", discard.PREFIX + "0" * 16):
        (container / name).mkdir(parents=True)
    (tmp_path / (discard.PREFIX + "1" * 16)).mkdir()
    assert [p.name for p, _kind in fleet_storage.inventory(tmp_path)] == ["eph-task-abc123"]


# --- a pass over ended jobs ----------------------------------------------------

def git(*args):
    done = subprocess.run(["git", *map(str, args)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """Dead jobs with a pushed worktree and a TMPDIR, both full of small files."""
    primary = tmp_path / "repo"
    git("init", "-q", "--bare", tmp_path / "remote.git")
    git("clone", "-q", tmp_path / "remote.git", primary)
    git("-C", primary, "config", "user.name", "F")
    git("-C", primary, "config", "user.email", "f@example.invalid")
    (primary / ".gitignore").write_text(".work/\ntarget/\n")
    git("-C", primary, "add", ".")
    git("-C", primary, "commit", "-qm", "fixture")
    git("-C", primary, "push", "-q", "origin", "HEAD")
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(eph, "JOB_TMP_PARENT", tmp_path / "tmp")
    monkeypatch.setattr(event_cleanup, "in_use", lambda _p: False)
    monkeypatch.setattr(eph, "account_slot_released", lambda *a, **k: None)
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_panes", lambda _a: NullPanes(live=set()))
    root = tmp_path / "state"
    (root / "crew").mkdir(parents=True)

    def job(name, **fields):
        tree = tmp_path / "repo-wt" / name
        git("-C", primary, "worktree", "add", "-q", "-b", f"wt/{name}", tree)
        fill(tree / ".work")
        fill(tree / "target")
        (tree / "target" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        req = eph.Request(job="task", item="it-1", repo=None, pr=None)
        rec = eph.plan(req, root=root, policy=config.Ephemeral(max_agents=10), actor="boss",
                       administrator="boss", host=None, now=NOW, name=name,
                       role_of=lambda n: "administrator" if n == "boss" else None)
        rec.update(state=eph.ENDING, workspace=str(tree), worktree_of=str(primary), ended_at=NOW,
                   result=dict(verdict="done", summary="own result", cause="report", at=NOW))
        rec.update(fields)
        eph.write(root, rec)
        eph.make_job_tmpdir(rec)
        fill(eph.job_tmpdir(rec))
        return rec
    return types.SimpleNamespace(
        root=root, primary=primary, job=job,
        args=cli._parse_args(["--root", str(root), "agent", "spawn", "--reap"]))


NAMES = ["eph-task-00000a", "eph-task-00000b", "eph-task-00000c"]


def test_the_reap_ends_every_job_without_deleting_a_file_and_later_passes_delete_them(
        fleet, disk, capsys):
    jobs = [fleet.job(name) for name in NAMES]
    assert cli._spawn_reap(fleet.args, quiet=True, reclaim=False) == cli.OK
    assert disk.deleted == []                               # the crew restarts now
    for rec in jobs:
        done = eph.read(fleet.root, rec["name"])
        assert done["state"] == eph.DONE
        assert done["workspace_teardown"] == done["tmpdir_teardown"] == "removed"
        assert not Path(rec["workspace"]).exists() and not eph.job_tmpdir(rec).exists()
        assert set(done["teardown_seconds"]) == set(eph.TEARDOWN_PARTS)
    assert git("-C", fleet.primary, "worktree", "list").count("\n") == 0
    err = capsys.readouterr().err
    for name in NAMES:
        (line,) = [l for l in err.splitlines() if f"tend teardown={name} wall_s=" in l]
        assert all(f" {part}_s=" in line for part in eph.TEARDOWN_PARTS)
    passes = 0
    while receipts(fleet.root):
        start, passes = disk.now, passes + 1
        cli._spawn_reclaim(fleet.args)
        assert disk.now - start <= discard.PASS_S
    # 3 jobs x (30 in .work, 30 and a tag in target, 30 in TMPDIR, .git and .gitignore)
    assert len(disk.deleted) == 3 * 93 and passes == 5
    assert not list(fleet.root.parent.rglob(discard.PREFIX + "*"))


@pytest.fixture
def deletions(fleet, monkeypatch):
    """(lock free, job state) at each deletion a teardown starts.

    Recorded, never raised: finish() turns an error into a line of text, so a probe
    that raised under the held lock was lost and only the later, good call counted."""
    seen, real = [], discard.drain

    def drain(root, *, owner, **kw):
        with eph._lock_file(root, f".teardown-{owner}.lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                free = True
            except BlockingIOError:
                free = False
        seen.append((free, eph.read(root, owner)["state"]))
        return real(root, owner=owner, **kw)
    monkeypatch.setattr(discard, "drain", drain)
    return seen


def test_a_teardown_outside_a_pass_still_deletes_the_files_itself(fleet, deletions, capsys):
    rec = fleet.job(NAMES[0])
    eph.teardown(fleet.root, rec["name"], kill_session=lambda _s: None)
    assert deletions == [(True, eph.DONE)]                  # slot free, lock free, then the files
    assert receipts(fleet.root) == [] and not list(fleet.root.parent.rglob(discard.PREFIX + "*"))
    assert "tend teardown=" not in capsys.readouterr().err


def test_a_teardown_that_does_not_wait_is_seen_deleting_under_its_lock(
        fleet, deletions, monkeypatch):
    """The check above can fail: without later() the files go while the lock is held."""
    rec = fleet.job(NAMES[0])
    monkeypatch.setattr(discard, "later", contextlib.nullcontext)
    eph.teardown(fleet.root, rec["name"], kill_session=lambda _s: None)
    assert (False, eph.ENDING) in deletions


@pytest.mark.parametrize("at", range(4))
def test_a_teardown_killed_at_any_rename_is_finished_by_the_next_pass(fleet, monkeypatch, at):
    """target/, the worktree, TMPDIR, and after all three."""
    rec = fleet.job(NAMES[0])
    real, calls = discard.aside, []

    def aside(*args, **kw):
        if len(calls) == at:
            raise Killed
        calls.append(args[1])
        return real(*args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(discard, "aside", aside)
        if at == 3:
            patch.setattr(eph, "retire_settings", lambda *a, **k: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            cli._spawn_reap(fleet.args, quiet=True, reclaim=False)
    assert eph.read(fleet.root, rec["name"])["state"] == eph.ENDING
    cli._spawn_reap(fleet.args, quiet=True)
    assert eph.read(fleet.root, rec["name"])["state"] == eph.DONE
    assert not Path(rec["workspace"]).exists() and not eph.job_tmpdir(rec).exists()
    assert receipts(fleet.root) == [] and not list(fleet.root.parent.rglob(discard.PREFIX + "*"))


def test_work_that_exists_nowhere_else_stays_in_its_place(fleet, monkeypatch):
    rec, clean = fleet.job(NAMES[0]), fleet.job(NAMES[1])
    tree = Path(rec["workspace"])
    (tree / "source").write_text("only here\n")
    git("-C", tree, "add", "source")
    git("-C", tree, "commit", "-qm", "unpushed")
    git("-C", fleet.primary, "remote", "set-url", "--push", "origin", fleet.root / "no-such-remote")
    for _pass in range(2):
        cli._spawn_reap(fleet.args, quiet=True)
    assert (tree / "source").read_text() == "only here\n"
    assert len(list((tree / ".work").rglob("f*"))) == 30
    assert git("-C", tree, "log", "-1", "--format=%s") == "unpushed"
    assert eph.read(fleet.root, rec["name"])["workspace_teardown"].startswith("kept")
    assert not Path(clean["workspace"]).exists()


def test_a_pass_without_time_left_keeps_the_trees_for_the_sweep(fleet, monkeypatch):
    rec = fleet.job(NAMES[0])
    with monkeypatch.context() as patch:
        patch.setattr(eph, "TEARDOWN_PASS_S", 0.0)
        cli._spawn_reap(fleet.args, quiet=True, reclaim=False)
    done = eph.read(fleet.root, rec["name"])
    assert done["state"] == eph.DONE and "time for this pass used up" in done["workspace_teardown"]
    assert Path(rec["workspace"]).is_dir() and not eph.job_tmpdir(rec).exists()
    eph.reap_ended(fleet.root, config.Ephemeral(max_agents=10))
    assert not Path(rec["workspace"]).exists()


@pytest.fixture
def kept(fleet, monkeypatch):
    """An ended job whose tree got no time, as the walk over ended trees meets it.

    That walk runs in the next pass, also before the crew restarts."""
    from shantytown import ephemeral_worktrees as ew
    rec = fleet.job(NAMES[0])
    with monkeypatch.context() as patch:
        patch.setattr(eph, "TEARDOWN_PASS_S", 0.0)
        cli._spawn_reap(fleet.args, quiet=True, reclaim=False)
    tree = Path(rec["workspace"])
    assert tree.is_dir()
    discard.drain(fleet.root)                               # its TMPDIR, which did go
    assert receipts(fleet.root) == []
    monkeypatch.setattr(ew, "inventory", lambda: [tree] if tree.exists() else [])
    return tree


def test_the_walk_over_ended_trees_deletes_nothing_before_the_crew_restarts(
        fleet, kept, disk, capsys):
    files = sum(len(names) for _d, _s, names in os.walk(kept))
    assert cli._spawn_reap(fleet.args, quiet=True, reclaim=False) == cli.OK
    (receipt,) = receipts(fleet.root)
    row = json.loads(receipt.read_text())
    assert (row["source"], row["owner"]) == (str(kept), kept.name)
    assert disk.deleted == [] and left(fleet.root) == files > 60
    assert not kept.exists()
    assert git("-C", fleet.primary, "worktree", "list").count("\n") == 0
    assert f"{kept}: removed" in capsys.readouterr().err
    assert eph.read(fleet.root, kept.name)["worktree_sweep"]["result"] == "removed orphan"
    while receipts(fleet.root):
        cli._spawn_reclaim(fleet.args)
    assert len(disk.deleted) == files and not Path(row["path"]).exists()


@pytest.mark.parametrize("step", ["aside", "prune"])
def test_the_walk_killed_around_the_rename_loses_no_folder(fleet, kept, monkeypatch, step):
    real = event_cleanup.git

    def killed(*args, **kw):
        if step == "aside" or "prune" in args:
            raise Killed
        return real(*args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(*((discard, "aside") if step == "aside" else (event_cleanup, "git")), killed)
        with pytest.raises(Killed):
            cli._spawn_reap(fleet.args, quiet=True, reclaim=False)
    assert kept.is_dir() == (step == "aside") and len(receipts(fleet.root)) == (step == "prune")
    # The walk tries one tree only every few hours; the next one is due now.
    monkeypatch.setattr(eph, "SWEEP_INTERVAL_S", 0)
    cli._spawn_reap(fleet.args, quiet=True)
    assert not kept.exists() and receipts(fleet.root) == []
    assert not list(fleet.root.parent.rglob(discard.PREFIX + "*"))


def test_the_walk_keeps_a_tree_that_cannot_be_moved(fleet, kept, monkeypatch, capsys):
    table = fleet.root / "mountinfo"
    table.write_text(f"1 1 0:1 / {kept}/target/d1 rw - ext4 /dev/x rw\n")
    monkeypatch.setattr(job_tmp, "_MOUNTINFO", table)
    cli._spawn_reap(fleet.args, quiet=True, reclaim=False)
    assert f"{kept}: kept (mount inside)" in capsys.readouterr().err
    assert len(list((kept / "target").rglob("f*"))) == 30 and receipts(fleet.root) == []
    assert "worktree_reaping" not in eph.read(fleet.root, kept.name)
    assert str(kept) in git("-C", fleet.primary, "worktree", "list")


def test_the_walk_on_its_own_deletes_the_files_itself(fleet, kept):
    from shantytown import ephemeral_worktrees as ew
    assert ew.reap_worktrees(fleet.root, pane_alive=lambda _p: False)[0].endswith(": removed")
    assert receipts(fleet.root) == [] and not list(fleet.root.parent.rglob(discard.PREFIX + "*"))


def test_a_slow_size_walk_ends_but_still_finds_a_foreign_link(tmp_path, monkeypatch):
    tree = fill(tmp_path / "tree")
    full = event_cleanup.allocated(tree)
    monkeypatch.setattr(event_cleanup, "SIZE_S", 0.0)
    assert 0 < event_cleanup.allocated(tree) < full         # a lower bound
    (tree / "d2" / "elsewhere").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="nested link"):
        event_cleanup.allocated(tree)
    with event_cleanup.bounded(0), pytest.raises(ValueError, match="time for this pass"):
        event_cleanup.allocated(tree)


@pytest.mark.parametrize("end", ["normal", "early", "crash", "dry-run"])
def test_tend_restarts_the_crew_before_it_deletes_files(tmp_path, monkeypatch, capsys, end):
    from tests.test_tend import _Args, _Panes, _Runtime, _roster
    root, order = _roster(tmp_path, {"ellie": {"role": "worker", "pane": "p-ellie"}}), []

    class Runtime(_Runtime):
        def start(self, card, session):
            order.append("restart")
            return super().start(card, session)
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: _Panes(live=set()))
    monkeypatch.setattr(cli, "_runtime", lambda a, p: Runtime())
    monkeypatch.setattr(eph, "_storage_job_end", lambda _r: order.append("storage"))
    reap = cli._spawn_reap

    def ending(a, **kw):
        assert kw["reclaim"] is False
        if not kw["dry_run"]:
            with eph.storage_once(a.root):
                eph._STORAGE_PASS.get()[str(a.root)] = a.root   # as one ended job does
        order.append("reap")
        return reap(a, **kw)
    monkeypatch.setattr(cli, "_spawn_reap", ending)
    monkeypatch.setattr(cli, "_spawn_reclaim",
                        lambda a, *, dry_run: (order.append(f"reclaim dry_run={dry_run}"), ([], []))[1])
    args = _Args(root, backend="files", dry_run=end == "dry-run")
    if end == "early":
        monkeypatch.setattr(cli, "_window_launch_gate", lambda a: cli.REFUSED)
        assert cli._tend_once(args) == cli.REFUSED
    elif end == "crash":
        monkeypatch.setattr(cli, "_governors", lambda a: (_ for _ in ()).throw(RuntimeError("x")))
        with pytest.raises(RuntimeError):
            cli._tend_once(args)
    else:
        cli._tend_once(args)
    assert order == {"normal": ["reap", "restart", "storage", "reclaim dry_run=False"],
                     "early": ["reap", "storage", "reclaim dry_run=False"],
                     "crash": ["reap", "storage", "reclaim dry_run=False"],
                     "dry-run": ["reap", "reclaim dry_run=True"]}[end]
