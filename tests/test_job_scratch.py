"""A finished job's Claude Code scratch folder goes; evidence and open work stay."""
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
import uuid

import pytest

from shantytown import ephemeral as eph, event_cleanup, job_scratch as js, scratch_git_work as work
from shantytown.stats import _claude_project_dir
from test_ephemeral import UNSAFE, _make_unsafe


@pytest.fixture(autouse=True)
def plain_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.invalid")


def git(*args):
    done = subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "protocol.file.allow=always",
                           *map(str, args)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class Host:
    def __init__(self, tmp):
        self.root, self.home, self.scratch = tmp / "st", tmp / "home", tmp / "s"
        self.tmp, self.now = tmp, time.time()
        (self.home / "sessions").mkdir(parents=True)
        self.scratch.mkdir()
        self.sessions = {}

    def job(self, name, verdict="done", age_h=1, **extra):
        workspace = self.tmp / "wt" / name
        session = self.sessions[name] = str(uuid.uuid4())
        project = self.home / "projects" / _claude_project_dir(str(workspace))
        project.mkdir(parents=True)
        (project / f"{session}.jsonl").write_text("{}\n")
        folder = self.folder(name)
        (folder / "scratchpad").mkdir(parents=True)
        (folder / "scratchpad/blob").write_bytes(b"x" * 65536)
        ended = self.now - age_h * 3600
        rec = dict(name=name, job="task", item="x-1", state=eph.DONE, workspace=str(workspace),
                   worktree_of=str(self.tmp / "primary"), spawned_at=ended - 60, torn_down_at=ended,
                   result=dict(verdict=verdict, at=ended, reason="ok"))
        rec.update(extra)
        with eph.lock(self.root):
            eph.write(self.root, rec)
        return folder

    def folder(self, name):
        return self.scratch / js.folder_name(self.sessions[name])

    def live(self, name, pid=None, start=None):
        pid = os.getpid() if pid is None else pid
        if start is None and Path(f"/proc/{pid}/stat").exists():
            start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        (self.home / "sessions" / f"{pid}.json").write_text(json.dumps(
            dict(pid=pid, procStart=start, sessionId=self.sessions[name])))

    def sweep(self, mode="remove", busy=lambda _p: False, now=None):
        return js.sweep(self.root, SimpleNamespace(scratch_reap=mode), now=now or self.now,
                        home=self.home, scratch=self.scratch, busy=busy)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_mode_is_checked_and_off_by_default(tmp_path):
    from shantytown import config

    def parse(table):
        return config._ephemeral(tmp_path / "c.toml", table).scratch_reap
    assert parse({}) == "off" and [parse({"scratch_reap": m}) for m in js.MODES] == list(js.MODES)
    for bad in ("yes", True, 1, []):
        with pytest.raises(config.ConfigError, match="scratch_reap"):
            parse({"scratch_reap": bad})


def test_folder_name_is_the_one_claude_code_uses():
    # The rule was checked against live sessions; this pins it on a made-up id.
    assert js.folder_name("00000000-1111-2222-3333-444444444444") == "615760850646"


@pytest.mark.parametrize("verdict", ["done", "approve", "request-changes"])
def test_finished_job_loses_its_folder_at_once(host, verdict):
    folder = host.job("eph-task-aaaaaa", verdict)
    [row] = host.sweep()
    assert not folder.exists() and row["result"] == "removed" and row["bytes"] >= 65536
    saved = eph.read(host.root, "eph-task-aaaaaa")["scratch_reap"]
    assert saved["settled"] and saved["folders"][0]["path"] == str(folder)
    assert host.sweep(now=host.now + 7200) == []


@pytest.mark.parametrize("verdict", ["failed", "blocked", None])
def test_evidence_of_an_unfinished_job_stays_two_days(host, verdict):
    # An idle job reads state done with verdict failed: the verdict decides, not the state.
    folder = host.job("eph-task-aaaaaa", verdict)
    assert host.sweep() == [] and folder.exists()
    assert host.sweep(now=host.now + js.KEEP_S)[0]["result"] == "removed"
    assert not folder.exists()


def test_off_does_nothing_and_list_only_reports(host):
    folder = host.job("eph-task-aaaaaa")
    assert host.sweep("off") == [] and host.sweep("list")[0]["result"] == "would remove"
    assert folder.exists()
    assert host.sweep("list", now=host.now + 7200) == []         # reported once
    assert host.sweep()[0]["result"] == "removed"                # a listing never blocks the removal


def test_live_session_keeps_its_folder_and_a_reused_pid_does_not(host):
    folder = host.job("eph-task-aaaaaa")
    host.live("eph-task-aaaaaa")
    assert host.sweep()[0]["result"] == "kept: its session is live"
    assert folder.exists()
    if Path("/proc/self/stat").exists():
        host.live("eph-task-aaaaaa", start="1")
        assert host.sweep(now=host.now + js.RETRY_S)[0]["result"] == "removed"


def test_unreadable_session_record_keeps_every_folder(host):
    folder = host.job("eph-task-aaaaaa")
    (host.home / "sessions/9.json").write_text("{")
    assert host.sweep()[0]["result"].startswith("kept: unknown") and folder.exists()


@pytest.mark.parametrize("answer,why", [(True, "in use"), (None, "process state unknown")])
def test_use_or_unknown_use_keeps_the_folder(host, answer, why):
    folder = host.job("eph-task-aaaaaa")
    assert host.sweep(busy=lambda _p: answer)[0]["result"] == f"kept: {why}" and folder.exists()


def test_use_that_starts_during_the_checks_keeps_the_folder(host):
    folder = host.job("eph-task-aaaaaa")
    answers = iter([False, True])
    assert host.sweep(busy=lambda _p: next(answers))[0]["result"] == "kept: in use"
    assert folder.exists()


def test_kept_folder_is_retried_hourly_not_every_pass(host):
    host.job("eph-task-aaaaaa")
    assert host.sweep(busy=lambda _p: True)
    assert host.sweep(now=host.now + 60) == []
    assert host.sweep(now=host.now + js.RETRY_S)[0]["result"] == "removed"


def test_folder_named_in_the_result_stays(host):
    folder = host.job("eph-task-aaaaaa")
    rec = eph.read(host.root, "eph-task-aaaaaa")
    rec["result"]["reason"] = f"log: {folder}/scratchpad/run.log"
    with eph.lock(host.root):
        eph.write(host.root, rec)
    assert host.sweep()[0]["result"] == "kept: the job result names it" and folder.exists()


def test_a_shared_checkout_is_never_taken_for_the_job(host):
    folder = host.job("eph-task-aaaaaa")
    rec = eph.read(host.root, "eph-task-aaaaaa")
    for change in (dict(worktree_of=None), dict(name="eph-task-bbbbbb")):
        assert js.folders({**rec, **change}, host.home, host.scratch) == []
    assert js.folders(rec, host.home, host.scratch) == [folder]


def test_a_live_job_is_no_candidate(host):
    folder = host.job("eph-task-aaaaaa", state=eph.LIVE)
    assert host.sweep() == [] and folder.exists()


def test_read_only_tree_goes_and_a_link_is_not_followed(host):
    folder = host.job("eph-task-aaaaaa")
    outside = host.tmp / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    (folder / "link").symlink_to(outside)
    (folder / "mod").mkdir()
    (folder / "mod/go.mod").write_text("m")
    (folder / "mod").chmod(0o555)
    assert host.sweep()[0]["result"] == "removed"
    assert not folder.exists() and (outside / "keep").exists()


def test_mount_inside_keeps_everything(host, monkeypatch):
    folder = host.job("eph-task-aaaaaa")
    real = os.path.ismount
    monkeypatch.setattr(js.os.path, "ismount", lambda p: str(p).endswith("scratchpad") or real(p))
    assert host.sweep()[0]["result"] == "kept: a mount inside"
    assert (folder / "scratchpad/blob").exists()


def test_one_pass_is_bounded(host):
    for n in range(js.BATCH + 2):
        host.job(f"eph-task-{n:06x}")
    assert len(host.sweep()) == js.BATCH and len(host.sweep()) == 2


def test_open_git_work_in_the_folder_keeps_it(host):
    folder = host.job("eph-task-aaaaaa")
    git("init", folder / "scratchpad/a/b/c/d/e/f")
    (folder / "scratchpad/a/b/c/d/e/f/new").write_text("x")
    row = host.sweep()[0]
    assert row["result"].startswith("kept: git work: uncommitted changes") and folder.exists()


@pytest.fixture
def clone(tmp_path):
    up, seed = tmp_path / "up", tmp_path / "seed"
    git("init", "--bare", up)
    git("clone", up, seed)
    (seed / "a").write_text("a\n")
    git("-C", seed, "add", "a")
    git("-C", seed, "commit", "-m", "a")
    git("-C", seed, "push", "origin", "HEAD:main")
    git("-C", up, "symbolic-ref", "HEAD", "refs/heads/main")
    top = tmp_path / "top"
    top.mkdir()
    git("clone", up, top / "r")
    return SimpleNamespace(top=top, r=top / "r", up=up, tmp=tmp_path)


def commit(repo):
    git("-C", repo, "commit", "--allow-empty", "-m", "w")


def hidden_ref(c, ref):
    git("-C", c.r, "checkout", "--detach")
    commit(c.r)
    git("-C", c.r, "update-ref", ref, "HEAD")
    git("-C", c.r, "checkout", "main")


def bare_with_edit(c):
    git("clone", "--bare", c.up, c.top / "b.git")
    git("-C", c.top / "b.git", "worktree", "add", c.top / "b.git/feature", "main")
    (c.top / "b.git/feature/a").write_text("edit\n")


def outside_worktree(c):
    git("-C", c.r, "worktree", "add", "--detach", c.tmp / "out", "origin/main")


def filtered(c):
    git("-C", c.r, "config", "filter.x.clean", f"touch {c.tmp / 'ran'}")
    (c.r / ".git/info/attributes").write_text("* filter=x\n")


def hide(c, flag):
    git("-C", c.r, "update-index", flag, "a")
    (c.r / "a").write_text("edit\n")


def quiet_untracked(c):
    git("-C", c.r, "config", "status.showUntrackedFiles", "no")
    (c.r / "new").write_text("x")


def stash(c):
    (c.r / "a").write_text("edit\n")
    git("-C", c.r, "stash")


def inner_remote(c):
    git("clone", "--bare", c.up, c.top / "up2")
    git("-C", c.r, "remote", "set-url", "origin", c.top / "up2")


OPEN = {
    "edit": lambda c: (c.r / "a").write_text("edit\n"),
    "untracked": lambda c: (c.r / "new").write_text("x"),
    "untracked, hidden by config": quiet_untracked,
    "assume-unchanged": lambda c: hide(c, "--assume-unchanged"),
    "skip-worktree": lambda c: hide(c, "--skip-worktree"),
    "local commit": lambda c: commit(c.r),
    "stash": stash,
    "other ref": lambda c: hidden_ref(c, "refs/wip/x"),
    "ref of no remote": lambda c: hidden_ref(c, "refs/remotes/none/x"),
    "remote inside the folder": inner_remote,
    "worktree outside": outside_worktree,
    "worktree inside a bare repository": bare_with_edit,
    "own filter": filtered,
    "renamed .git": lambda c: (c.r / ".git").rename(c.r / "dotgit"),
    "broken .git": lambda c: ((c.top / "x").mkdir(), (c.top / "x/.git").write_text("gitdir: /none\n")),
}


@pytest.mark.parametrize("case", OPEN)
def test_open_work_is_found(clone, case):
    assert work.open_work(clone.top, 60) is None
    OPEN[case](clone)
    assert work.open_work(clone.top, 60)
    assert not (clone.tmp / "ran").exists()


def test_time_over_is_open_work(clone):
    assert "time over" in work.open_work(clone.top, 0)


def test_real_use_is_seen(host):
    folder = host.job("eph-task-aaaaaa")
    with (folder / "scratchpad/blob").open():
        assert event_cleanup.in_use(folder) is True
    assert event_cleanup.in_use(folder) in (False, None)


def test_usage_waits_for_end_and_delivery_and_keeps_files(host, monkeypatch):
    from shantytown import ephemeral_archive

    name = "eph-task-aaaaaa"
    folder = host.job(name)
    live = "eph-task-bbbbbb"
    host.job(live, state=eph.LIVE)
    delivered = {live}
    monkeypatch.setattr(ephemeral_archive, "result_event_delivered", lambda root, n: n in delivered)
    monkeypatch.setattr(eph, "JOB_TMP_PARENT", host.tmp)
    (folder / "node_modules").symlink_to(host.tmp, target_is_directory=True)
    js.observe(host.root, home=host.home, scratch=host.scratch)
    assert all("scratch_usage" not in eph.read(host.root, n) for n in (name, live))
    delivered.add(name)
    js.observe(host.root, home=host.home, scratch=host.scratch)
    [row] = eph.read(host.root, name)["scratch_usage"]["folders"]
    assert row["path"] == str(folder) and 65536 <= row["bytes"] < 1024**2
    assert not row["over_500_mib"] and (folder / "scratchpad/blob").exists()


def test_usage_timeout_is_unknown(host, monkeypatch):
    from shantytown import ephemeral_archive

    name = "eph-task-aaaaaa"
    folder = host.job(name)
    monkeypatch.setattr(ephemeral_archive, "result_event_delivered", lambda *_: True)
    monkeypatch.setattr(eph, "JOB_TMP_PARENT", host.tmp)

    # Exercise the actual subprocess timeout without depending on disk speed.
    du = host.tmp / "du"
    du.write_text("#!/bin/sh\nexec sleep 10\n")
    du.chmod(0o755)
    monkeypatch.setenv("PATH", str(host.tmp) + os.pathsep + os.environ["PATH"])
    start = time.monotonic()
    js.observe(host.root, home=host.home, scratch=host.scratch)
    assert time.monotonic() - start >= 2
    du.unlink()
    js.observe(host.root, home=host.home, scratch=host.scratch)
    [row] = eph.read(host.root, name)["scratch_usage"]["folders"]
    assert row == dict(path=str(folder), bytes="unknown")


@pytest.mark.parametrize("extra", [0, 1])
def test_usage_flags_only_above_limit(tmp_path, monkeypatch, extra):
    size = 500 * 1024 + extra
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=str(size)))
    assert js._usage(tmp_path, 1)["over_500_mib"] is bool(extra)


@pytest.mark.parametrize("elapsed", [3, 4.9])
def test_usage_resumes_across_passes(host, monkeypatch, elapsed):
    from shantytown import ephemeral_archive

    name = "eph-task-aaaaaa"
    first = host.job(name)
    second = host.tmp / "second"
    second.mkdir()
    monkeypatch.setattr(ephemeral_archive, "result_event_delivered", lambda *_: True)
    monkeypatch.setattr(eph, "job_tmpdir", lambda rec: second)
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(js, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    calls = []

    def probe(cmd, *, timeout, **kwargs):
        calls.append((cmd[-1], timeout))
        clock.now += timeout
        return SimpleNamespace(stdout=b"1")

    monkeypatch.setattr(subprocess, "run", probe)
    folders = js.folders

    def discover(*args):
        clock.now = elapsed
        return folders(*args)

    monkeypatch.setattr(js, "folders", discover)
    js.observe(host.root, home=host.home, scratch=host.scratch)
    assert calls == ([(str(first), 2)] if elapsed == 3 else [])
    assert "scratch_usage" not in eph.read(host.root, name)
    monkeypatch.setattr(js, "folders", folders)
    js.observe(host.root, home=host.home, scratch=host.scratch)
    assert calls == [(str(first), 2), (str(second), 2)]
    rows = eph.read(host.root, name)["scratch_usage"]["folders"]
    assert [(r["path"], r["bytes"]) for r in rows] == [(str(first), 1024), (str(second), 1024)]


@pytest.mark.parametrize("unsafe", UNSAFE)
@pytest.mark.parametrize("when", ["before the scan", "after the scan"])
def test_the_record_is_checked_before_its_scratch_folder_goes(host, monkeypatch, unsafe, when):
    """The folder went first, and only the receipt's write refused the record."""
    spoiled = host.job("eph-task-aaaaaa", age_h=2)
    healthy = host.job("eph-task-bbbbbb")
    path, scan, restore = eph.record_path(host.root, "eph-task-aaaaaa"), eph.records, None
    if when == "before the scan":
        restore = _make_unsafe(monkeypatch, path, unsafe)
    else:
        def records(*a, **k):
            nonlocal restore
            rows = scan(*a, **k)
            restore = restore or _make_unsafe(monkeypatch, path, unsafe)
            return rows
        monkeypatch.setattr(eph, "records", records)
    modes, real = [], js.remove
    monkeypatch.setattr(js, "remove", lambda folder, rec, **k: (
        modes.append(path.stat().st_mode & 0o022), real(folder, rec, **k))[1])
    rows = host.sweep()
    assert not healthy.exists()         # one bad record does not stop the pass
    if unsafe == "mode":
        assert len(rows) == 2 and not spoiled.exists() and modes == [0, 0]
        return
    assert [row["name"] for row in rows] == ["eph-task-bbbbbb"] and spoiled.exists()
    restore()
    assert [row["name"] for row in host.sweep()] == ["eph-task-aaaaaa"] and not spoiled.exists()


def test_a_record_that_changed_since_the_scan_is_judged_again(host, monkeypatch):
    folder, scan = host.job("eph-task-aaaaaa"), eph.records

    def records(*a, **k):
        rows = scan(*a, **k)
        rec = eph.read(host.root, "eph-task-aaaaaa")
        with eph.lock(host.root):
            eph.write(host.root, dict(rec, result=dict(rec["result"], verdict="failed")))
        return rows
    monkeypatch.setattr(eph, "records", records)
    assert host.sweep() == [] and folder.exists()
