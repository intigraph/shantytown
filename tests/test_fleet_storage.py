"""st owns fleet storage lifecycle (aegis-wye3): owner records, TTL and pressure reaping."""
from __future__ import annotations

import json
import os
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from shantytown import fleet_storage as fs

LINUX_ONLY = pytest.mark.linux_only('/proc mounts and open-file inspection')

DAY = fs.DAY
Usage = namedtuple("Usage", "total used free")


@pytest.fixture(autouse=True)
def local_fs(monkeypatch):
    # The test tree lives on tmpfs; the real filesystem refusal is tested below.
    monkeypatch.setattr(fs, "fstype", lambda path: "ext4")


def sh(*args, cwd=None):
    # Detached Git maintenance can remove lock files while age() walks the tree.
    if args[0] == "git":
        args = ("git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args[1:])
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def checkout(base: Path, name: str, *, pushed=True, dirty=False) -> Path:
    remote = base / f"{name}.git"
    sh("git", "init", "-q", "--bare", str(remote))
    # Local pushes strip the client's -c settings. Detached maintenance on
    # the receiver can make the aged scratch tree look active again.
    sh("git", "config", "receive.autoGC", "false", cwd=remote)
    work = base / name
    sh("git", "clone", "-q", str(remote), str(work))
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        sh("git", "config", k, v, cwd=work)
    (work / "a").write_text("a")
    (work / ".gitignore").write_text("target/\n")
    sh("git", "add", "a", ".gitignore", cwd=work)
    sh("git", "commit", "-qm", "a", cwd=work)
    if pushed:
        sh("git", "push", "-q", "origin", "HEAD", cwd=work)
    if dirty:
        (work / "a").write_text("changed")
    return work


def cargo_target(tree: Path, size=4096) -> Path:
    t = tree / "target"
    t.mkdir()
    (t / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
    (t / "blob").write_bytes(b"x" * size)
    return t


def age(path: Path, days: float):
    then = os.stat(path).st_mtime - days * DAY
    for p in [path, *path.rglob("*")]:
        if not p.is_symlink():
            os.utime(p, (then, then))


@pytest.fixture
def world(tmp_path):
    mount = tmp_path / "mount"
    root = tmp_path / "st"
    mount.mkdir()
    root.mkdir()
    return mount, root


def run_reap(mount, root, **kw):
    kw.setdefault("crew", {"grant", "harding"})
    kw.setdefault("trigger", "job-end")
    kw.setdefault("floor_gb", 0)
    kw.setdefault("log", lambda _l: None)
    return fs.reap(mount, root, **kw)


@LINUX_ONLY
def test_unknown_owner_is_kept_and_reported_with_its_inferred_owner(world):
    mount, root = world
    scratch = mount / "grant-old-20261201"
    scratch.mkdir()
    cargo_target(scratch)
    age(scratch, 30)
    out = run_reap(mount, root, dry_run=False)
    assert scratch.exists() and (scratch / "target").exists()
    assert out["freed"] == {"build": 0, "whole": 0}
    [row] = fs.scan(mount, root, crew={"grant"})
    assert row["decision"] == "keep" and row["reason"].startswith("unknown owner")
    assert row["inferred_owner"] == "grant" and row["build_bytes"] > 0


@LINUX_ONLY
def test_expired_registered_scratch_with_pushed_work_is_deleted_and_counted(world, monkeypatch):
    mount, root = world
    scratch = mount / "harding-x"
    scratch.mkdir()
    work = checkout(scratch, "repo")
    target = cargo_target(work)
    fs.register(root, scratch, owner="harding", kind="crew-scratch", now=0, mount=mount)
    age(scratch, 5)
    # An unrelated unreadable process on a shared runner can veto cleanup.
    # Exercise both outcomes without depending on the host process table.
    monkeypatch.setattr(fs, "open_paths", lambda: (set(), True))
    held = run_reap(mount, root, dry_run=False)
    assert target.exists() and fs.read_record(root, scratch) is not None
    assert held["freed"] == {"build": 0, "whole": 0}

    monkeypatch.setattr(fs, "open_paths", lambda: (set(), False))
    out = run_reap(mount, root, dry_run=False)
    assert not scratch.exists(), out
    assert out["freed"]["build"] > 0 and out["freed"]["whole"] > 0
    assert fs.read_record(root, scratch) is None
    assert 'shantytown_eph_reaped_bytes_total{trigger="job-end"} ' in fs.metrics(root)
    assert 'trigger="job-end"} 0' not in fs.metrics(root)


@LINUX_ONLY
@pytest.mark.parametrize("pushed,dirty", [(False, False), (True, True)])
def test_unsynced_work_keeps_the_tree_but_loses_its_build_output(world, pushed, dirty):
    mount, root = world
    scratch = mount / "harding-held"
    scratch.mkdir()
    work = checkout(scratch, "repo", pushed=pushed, dirty=dirty)
    target = cargo_target(work)
    fs.register(root, scratch, owner="harding", kind="crew-scratch", now=0, mount=mount)
    age(scratch, 5)
    run_reap(mount, root, dry_run=False)
    assert (work / "a").exists() and not target.exists()


@LINUX_ONLY
def test_an_open_file_inside_keeps_everything(world):
    mount, root = world
    scratch = mount / "harding-live"
    scratch.mkdir()
    target = cargo_target(scratch)
    fs.register(root, scratch, owner="harding", kind="crew-scratch", now=0, mount=mount)
    age(scratch, 5)
    with (scratch / "open.log").open("w"):
        run_reap(mount, root, dry_run=False)
        assert scratch.exists() and target.exists()


@LINUX_ONLY
def test_within_ttl_only_pressure_takes_build_output_and_stops_when_free(world):
    mount, root = world
    trees = []
    for i in range(3):
        d = mount / f"harding-{i}"
        d.mkdir()
        trees.append((d, cargo_target(d)))
        fs.register(root, d, owner="harding", kind="crew-worktree", mount=mount)
        age(d, 3 - i)  # harding-0 is the oldest
    run_reap(mount, root, dry_run=False)
    assert all(t.exists() for _d, t in trees)
    def usage(_path):
        return Usage(0, 0, (119 if trees[0][1].exists() else 130) * fs.GB)

    out = run_reap(mount, root, trigger="pressure", floor_gb=50, dry_run=False, usage=usage)
    assert [t.exists() for _d, t in trees] == [False, True, True]
    assert "shortfall_bytes" not in out


def test_pressure_reports_shortfall_without_taking_unknown_or_busy_output(world, monkeypatch):
    mount, root = world
    busy, unknown = mount / "busy", mount / "unknown"
    busy.mkdir()
    unknown.mkdir()
    targets = [cargo_target(tree) for tree in (busy, unknown)]
    fs.register(root, busy, owner="test", kind="crew-scratch", mount=mount)
    monkeypatch.setattr(fs, "open_paths", lambda: ({str(targets[0] / "blob")}, False))
    lines = []
    out = fs.on_event(root, mount=mount, floor_gb=50, job_end=False,
                      usage=lambda _p: Usage(0, 0, 119 * fs.GB), log=lines.append)
    assert all(t.exists() for t in targets)
    assert out["shortfall_bytes"] == 11 * fs.GB
    assert json.loads(lines[-1])["shortfall_bytes"] == 11 * fs.GB


@LINUX_ONLY
def test_rehearsals_keep_the_newest_two_per_scope(world):
    mount, root = world
    base = mount / "rehearsals"
    base.mkdir()
    made = []
    for i, name in enumerate(["rel-0.19.15", "rel-0.19.16", "rel-0.19.18"]):
        d = base / name
        d.mkdir()
        (d / "pkg.tar.gz").write_bytes(b"x" * 100)
        fs.register(root, d, owner="dearing", kind="rehearsal", mount=mount)
        age(d, 10 - i)
        made.append(d)
    assert {fs.default_scope(d, "rehearsal") for d in made} == {"rel"}
    run_reap(mount, root, dry_run=False)
    assert [d.exists() for d in made] == [False, True, True]


@LINUX_ONLY
def test_preservation_bundles_are_never_reaped(world):
    mount, root = world
    base = mount / "crew-retire-bundles"
    base.mkdir()
    d = base / "wu"
    d.mkdir()
    fs.register(root, d, owner="harding", kind="bundle", mount=mount)
    age(d, 400)
    run_reap(mount, root, trigger="pressure", floor_gb=10 ** 6, dry_run=False)
    assert d.exists()


@LINUX_ONLY
def test_dry_run_deletes_nothing(world):
    mount, root = world
    scratch = mount / "harding-x"
    scratch.mkdir()
    cargo_target(scratch)
    fs.register(root, scratch, owner="harding", kind="crew-scratch", now=0, mount=mount)
    age(scratch, 5)
    out = run_reap(mount, root, dry_run=True)
    assert scratch.exists() and (scratch / "target").exists()
    assert out["freed"]["whole"] > 0 and all(a.get("dry_run") for a in out["actions"])


@LINUX_ONLY
def test_never_home_games_or_a_foreign_filesystem(world, monkeypatch):
    mount, root = world
    assert fs.forbidden(Path("/home/someone/work")) == "/home is never managed"
    assert "games" in fs.forbidden(mount / "SteamLibrary" / "steamapps")
    monkeypatch.setattr(fs, "fstype", lambda path: "ntfs3")
    d = mount / "x"
    d.mkdir()
    with pytest.raises(ValueError, match="ntfs3"):
        fs.register(root, d, owner="harding", kind="crew-scratch", mount=mount)
    assert fs.scan(mount, root, crew=set())[0]["decision"] == "keep"


def test_create_records_owner_and_ttl_with_the_path(world):
    mount, root = world
    p = fs.create(root, mount, "restore", "harding", "quipu-20261212")
    rec = fs.read_record(root, p)
    assert p == mount / "restore" / "quipu-20261212" and p.is_dir()
    assert rec["owner"] == "harding" and rec["ttl_s"] is None and rec["source"] == "created"


@LINUX_ONLY
def test_events_job_end_reads_records_only_and_pressure_is_rate_limited(world, monkeypatch):
    mount, root = world
    unregistered = mount / "grant-x"
    unregistered.mkdir()
    cargo_target(unregistered)
    scratch = mount / "harding-x"
    scratch.mkdir()
    fs.register(root, scratch, owner="harding", kind="crew-scratch", now=0, mount=mount)
    age(scratch, 5)
    plenty = lambda _p: Usage(0, 0, 10 ** 15)
    out = fs.on_event(root, mount=mount, floor_gb=50, job_end=True, usage=plenty,
                      log=lambda _l: None)
    assert not scratch.exists() and (unregistered / "target").exists()
    assert [a["path"] for a in out["actions"]] == [str(scratch)]
    low = lambda _p: Usage(0, 0, 130 * fs.GB - 1)
    calls = []
    monkeypatch.setattr(fs, "reap", lambda *a, **k: calls.append(k["trigger"]) or {})
    for free in (130, 131):
        assert fs.on_event(root, mount=mount, floor_gb=50, job_end=False, now=999,
                           usage=lambda _p: Usage(0, 0, free * fs.GB)) is None
    fs.on_event(root, mount=mount, floor_gb=50, job_end=False, usage=low, now=1000)
    fs.on_event(root, mount=mount, floor_gb=50, job_end=False, usage=low, now=1100)
    fs.on_event(root, mount=mount, floor_gb=50, job_end=False, usage=low, now=1700)
    assert calls == ["pressure", "pressure"]
    assert fs.on_event(root, mount=mount, floor_gb=50, job_end=False, usage=plenty) is None


def test_a_shared_repo_stash_does_not_hold_another_linked_worktree(world):
    mount, root = world
    primary = checkout(mount, "repo")
    (primary / "a").write_text("stashed")
    sh("git", "stash", "push", "-m", "primary work", cwd=primary)
    linked = mount / "harding-linked"
    sh("git", "worktree", "add", "-q", "-b", "wt/linked", str(linked), cwd=primary)
    sh("git", "push", "-q", "origin", "wt/linked", cwd=linked)
    assert fs.sync_state(primary) == "stash"
    assert fs.sync_state(linked) == ""
    (linked / "a").write_text("mine")
    sh("git", "stash", "push", "-m", "mine", cwd=linked)
    assert fs.sync_state(linked) == "stash"


@LINUX_ONLY
def test_pressure_takes_a_fresh_crew_scratch_build_output_but_not_its_evidence(world):
    mount, root = world
    scratch = mount / "malcolm-lab"
    scratch.mkdir()
    (scratch / "evidence.json").write_text("{}")
    target = cargo_target(scratch)
    fs.register(root, scratch, owner="malcolm", kind="crew-scratch", mount=mount)
    restore = mount / "restore"
    restore.mkdir()
    snap = restore / "quipu-20261212"
    snap.mkdir()
    fs.register(root, snap, owner="harding", kind="restore", mount=mount)
    cargo = mount / "cargo-targets"
    cargo.mkdir()
    built = cargo / "project-abc"
    built.mkdir()
    (built / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
    fs.register(root, built, owner="harding", kind="cargo-target", mount=mount)
    run_reap(mount, root, trigger="pressure", floor_gb=10 ** 6, dry_run=False)
    assert (scratch / "evidence.json").exists() and not target.exists()
    assert snap.exists(), "restore is the root lane's (D2), never crew st's"
    assert not built.exists()


@LINUX_ONLY
def test_a_removed_linked_worktree_is_pruned_from_its_repository(world):
    mount, root = world
    primary = checkout(mount, "repo")
    scratch = mount / "harding-wt"
    scratch.mkdir()
    linked = scratch / "tree"
    sh("git", "worktree", "add", "-q", "-b", "wt/x", str(linked), cwd=primary)
    sh("git", "push", "-q", "origin", "wt/x", cwd=linked)
    fs.register(root, scratch, owner="harding", kind="crew-worktree", now=0, mount=mount)
    age(scratch, 30)
    run_reap(mount, root, dry_run=False)
    assert not scratch.exists()
    listing = subprocess.run(["git", "-C", str(primary), "worktree", "list"],
                             capture_output=True, text=True).stdout
    assert str(linked) not in listing


@LINUX_ONLY
def test_eph_job_trees_are_left_to_the_eph_reaper(world):
    mount, root = world
    tree = mount / "worktrees" / "repo-abc-wt" / "eph-task-000001"
    tree.mkdir(parents=True)
    cargo_target(tree)
    out = run_reap(mount, root, trigger="pressure", floor_gb=10 ** 6, dry_run=False)
    assert tree.exists() and (tree / "target").exists() and out["actions"] == []


@LINUX_ONLY
def test_an_explicit_hold_keeps_even_build_output_until_registered_without_it(world):
    mount, root = world
    live = mount / "malcolm-4f4-fencefix"
    live.mkdir()
    target = cargo_target(live)
    fs.register(root, live, owner="malcolm", kind="crew-scratch", now=0, mount=mount,
                hold="until aegis-4f4 closes")
    age(live, 30)
    run_reap(mount, root, trigger="pressure", floor_gb=10 ** 6, dry_run=False)
    assert live.exists() and target.exists()
    [row] = fs.scan(mount, root, crew=set())
    assert row["reason"] == "held: until aegis-4f4 closes"
    fs.register(root, live, owner="malcolm", kind="crew-scratch", now=0, mount=mount)
    run_reap(mount, root, dry_run=False)
    assert not live.exists()


def test_hygiene_storage_mode_parses_without_a_new_verb():
    from shantytown import cli
    a = cli._parse_args(["ops", "hygiene", "--storage", "register", "/srv/x", "--owner", "malcolm",
                         "--kind", "rehearsal", "--hold", "until aegis-4f4 closes"])
    assert a.cmd == "hygiene" and a.storage[:2] == ["register", "/srv/x"]
    assert "--hold" in a.storage


def test_storage_main_registers_with_a_hold(world, capsys):
    mount, root = world
    d = mount / "rehearsals" / "aegis-4f4"
    d.mkdir(parents=True)
    assert fs.main(["register", str(d), "--owner", "malcolm", "--kind", "rehearsal",
                    "--mount", str(mount), "--hold", "until aegis-4f4 closes"], root=str(root)) == 0
    rec = fs.read_record(root, d)
    assert rec["hold"] == "until aegis-4f4 closes" and rec["scope"] == "aegis-4f4"


@LINUX_ONLY
def test_reap_holds_the_cleanup_lock_only_around_removal_and_refuses_when_busy(world, monkeypatch):
    # #1211: the cleanup lock is for local file work only, bounded, never across git.
    import fcntl
    from shantytown import event_cleanup as ec
    mount, root = world
    scratch = mount / "harding-x"
    scratch.mkdir()
    checkout(scratch, "repo")
    fs.register(root, scratch, owner="harding", kind="crew-scratch", now=0, mount=mount)
    age(scratch, 5)
    lock = fs.lock_path(root)
    real_sync = fs.sync_state

    seen, probing = [], [False]

    def sync_outside_lock(*args, **kw):
        if not probing[0]:
            return real_sync(*args, **kw)
        with lock.open("a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)   # raises if git ran under it
            fcntl.flock(probe, fcntl.LOCK_UN)
        seen.append(args)
        return real_sync(*args, **kw)
    monkeypatch.setattr(fs, "sync_state", sync_outside_lock)
    monkeypatch.setattr(ec, "LOCK_WAIT_S", 0.2)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        out = run_reap(mount, root, dry_run=False)
    assert scratch.exists()                                       # nothing deleted without the lock
    assert any(a.get("action") == "stopped" and "cleanup refused" in a["reason"]
               for a in out["actions"])
    probing[0] = True
    out = run_reap(mount, root, dry_run=False)
    assert not scratch.exists(), out
    assert seen                                                   # the git sync re-check ran, outside the lock


@LINUX_ONLY
def test_pressure_does_not_size_unreclaimable_trees(world, monkeypatch):
    mount, root = world
    for name in ('unknown', 'held', 'owned'):
        tree = mount / name
        tree.mkdir()
        if name != 'unknown':
            fs.register(root, tree, owner='grant', kind='crew-scratch', mount=mount,
                        hold='hold' if name == 'held' else '')
    sized = []
    monkeypatch.setattr(fs, 'du', lambda path: sized.append(path) or 10)
    run_reap(mount, root, trigger='pressure', floor_gb=10**6)
    assert sized == [mount / 'owned']
    assert len(fs.scan(mount, root, crew=set())) == 3
    assert set(sized) == set(mount.iterdir())
