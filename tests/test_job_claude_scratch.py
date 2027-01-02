"""A Claude job's temporary files on another disk: opt-in, bounded, and st's own to remove."""
import json
import os
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
import uuid

import pytest

from shantytown import cli, config, ephemeral as eph, job_scratch as js, job_tmp
from shantytown.stats import _claude_project_dir
from test_ephemeral import _launch_line, _st, store  # noqa: F401 - store is a fixture

NAME = "eph-task-aaaaaa"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Session records and transcripts are looked up under the home directory."""
    path = tmp_path / "home"
    (path / ".claude" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setattr(js, "base", lambda: tmp_path / "claude-tmp" / "s")
    return path / ".claude"


@pytest.fixture
def disk(tmp_path):
    path = tmp_path / "disk"
    path.mkdir(mode=0o700)
    return path


def policy(parent, jobs="all", minimum=0, **extra):
    return config._ephemeral(Path("c.toml"), dict(
        scratch_parent=str(parent), scratch_jobs=jobs, scratch_min_free_gb=minimum, **extra))


def reserve(root, parent, jobs="all", minimum=0, name=NAME, **extra):
    workspace = root / "wt" / name
    workspace.mkdir(parents=True, exist_ok=True)
    rec = dict(name=name, job="task", item="it-1", harness="claude", workspace=str(workspace),
               state=eph.LIVE, turns=3, delivery=dict(state="verified"), spawned_at=1.0)
    rec.update(extra)
    with eph.lock(root):
        job_tmp.reserve(root, rec, policy(parent, jobs, minimum))
    return rec


def fill(rec, size=65536):
    """What a session leaves: its scratchpad below claude-<uid>, and a mktemp file."""
    folder = Path(rec["scratch_tmpdir"])
    pad = folder / f"claude-{os.getuid()}" / "project" / "session" / "scratchpad"
    pad.mkdir(parents=True)
    (pad / "blob").write_bytes(b"x" * size)
    (folder / "tmp.file").write_bytes(b"x" * size)
    return folder


def finish(root, rec, verdict="done", reason="ok"):
    with eph.lock(root):
        eph.write(root, dict(eph.read(root, rec["name"]), result=dict(verdict=verdict, at=2.0, reason=reason)))


def teardown(root, rec, monkeypatch):
    monkeypatch.setattr(eph, "_try_remove_workspace", lambda *a, **kw: "kept")
    eph.teardown(root, rec["name"], kill_session=lambda _: None)
    return eph.read(root, rec["name"])


def sweep(root, mode="off", busy=lambda _p: False, later=0):
    import time
    return js.sweep(root, SimpleNamespace(scratch_reap=mode), busy=busy, now=time.time() + later)


REAL_IN_USE = js.event_cleanup.in_use


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """Other processes of this user must not decide a test; the in-use test puts it back."""
    monkeypatch.setattr(js.event_cleanup, "in_use", lambda _p: False)


# --- choosing the place ---------------------------------------------------------

@pytest.mark.parametrize("parent,jobs", [(False, "all"), (True, 0), (True, "")])
def test_off_leaves_record_environment_and_disk_alone(tmp_path, disk, parent, jobs):
    rec = reserve(tmp_path, disk if parent else "", jobs)
    saved = eph.read(tmp_path, NAME)
    assert saved == rec and not [key for key in saved if "scratch" in key]
    assert job_tmp.claude_env(rec) == {} and not list(disk.iterdir())


def test_a_placed_job_gets_both_variables_and_one_private_folder(tmp_path, disk):
    rec = reserve(tmp_path, disk)
    folder = Path(rec["scratch_tmpdir"])
    assert eph.read(tmp_path, NAME) == rec and list(disk.iterdir()) == [folder]
    assert folder.stat().st_mode & 0o777 == 0o700
    assert job_tmp.claude_env(rec) == {"TMPDIR": str(folder), "CLAUDE_CODE_TMPDIR": str(folder)}


@pytest.mark.parametrize("bad,why", [("link", "symlink"), ("missing", "No such file"), ("space", "free space"),
                                     ("owner", "user-owned"), ("mode", "0700"), ("limit", "limit")])
def test_fallback_is_todays_launch_with_the_reason_recorded(tmp_path, disk, monkeypatch, capsys, bad, why):
    parent, jobs, minimum = disk, 1, 0
    if bad == "link":
        parent = tmp_path / "link"
        parent.symlink_to(disk)
    elif bad == "missing":
        parent = tmp_path / "missing"
    elif bad == "mode":
        disk.chmod(0o755)
    elif bad == "space":
        minimum = 10**12
    elif bad == "limit":
        reserve(tmp_path, disk, 1, name="eph-task-bbbbbb")
    elif bad == "owner":
        real = job_tmp._private

        def foreign(info):
            values = list(info)
            values[4] = os.getuid() + 1
            real(os.stat_result(values))
        monkeypatch.setattr(job_tmp, "_private", foreign)
    before = set(disk.iterdir())
    rec = reserve(tmp_path, parent, jobs, minimum)
    assert why in eph.read(tmp_path, NAME)["scratch_fallback"] and why in capsys.readouterr().err
    # No folder is named: the job has none of its own, it writes straight to /tmp.
    assert "scratch_tmpdir" not in rec and "scratch_identity" not in rec
    assert job_tmp.claude_env(rec) == {} and set(disk.iterdir()) == before


def test_codex_and_claude_jobs_share_one_limit(tmp_path, disk):
    reserve(tmp_path, disk, 1, name="eph-task-bbbbbb", harness="codex")
    assert "limit" in reserve(tmp_path, disk, 1)["scratch_fallback"]


def test_a_failed_ledger_write_leaves_no_folder(tmp_path, disk, monkeypatch):
    write = eph.write

    def fail(root, rec):
        write(root, rec)
        if rec.get("scratch_identity"):
            raise OSError("sync failed")
    with monkeypatch.context() as patch:
        patch.setattr(eph, "write", fail)
        with pytest.raises(OSError, match="sync failed"):
            reserve(tmp_path, disk)
    assert not list(disk.iterdir())
    assert not [key for key in eph.read(tmp_path, NAME) if "scratch" in key]


# --- through the real spawn -----------------------------------------------------

def enable(root, disk, jobs=1):
    path = root / "shantytown.toml"
    path.write_text(path.read_text().replace(
        "[ephemeral]", f'[ephemeral]\nscratch_parent = "{disk}"\nscratch_jobs = {jobs}'))


def spawn(root, *extra):
    return _st(root, "--ephemeral", "--job", "task", "--harness", "claude", "--repo", "o/n",
               "--item", "it-1", *extra)


@pytest.mark.parametrize("jobs", [0, 1])
def test_attended_launch_line(store, disk, jobs):  # noqa: F811
    root, _panes, launched = store
    enable(root, disk, jobs)
    assert spawn(root) == cli.OK
    (rec,) = eph.records(root)
    line = _launch_line(root, launched[0])
    named = re.findall(r"(?<!\S)(TMPDIR|CLAUDE_CODE_TMPDIR)=(\S+)", line)
    if jobs:
        assert named == [("TMPDIR", rec["scratch_tmpdir"]), ("CLAUDE_CODE_TMPDIR", rec["scratch_tmpdir"])]
        assert [str(path) for path in disk.iterdir()] == [rec["scratch_tmpdir"]]
    else:
        assert named == [] and not [key for key in rec if "scratch" in key] and not list(disk.iterdir())


@pytest.mark.parametrize("kind", ["uid", "apply"])
def test_a_job_st_cannot_place_says_why(store, disk, monkeypatch, kind):  # noqa: F811
    """Every unattended job has its own UID, so this is also the unattended case."""
    assert job_tmp.unplaceable(dict(job="task", uid_binding=dict(uid=51001))) == "the job runs under its own UID"
    assert job_tmp.unplaceable(dict(job="apply")) == "an apply can outlive its pane"
    assert not job_tmp.unplaceable(dict(job="review"))
    root, _panes, launched = store
    enable(root, disk)
    monkeypatch.setattr(job_tmp, "unplaceable", lambda rec: kind)
    assert spawn(root) == cli.OK
    (rec,) = eph.records(root)
    assert rec["scratch_fallback"] == kind and "scratch_tmpdir" not in rec and not list(disk.iterdir())
    assert "TMPDIR=" not in _launch_line(root, launched[0])


def test_launch_refuses_a_replaced_folder(tmp_path, disk):
    rec = reserve(tmp_path, disk)
    folder = Path(rec["scratch_tmpdir"])
    folder.rename(disk / "moved")
    folder.mkdir(mode=0o700)
    with pytest.raises(eph.Refused, match="not the reserved one"):
        job_tmp.claude_env(rec)


def test_crash_between_reserving_and_starting_leaves_no_folder(store, disk, monkeypatch):  # noqa: F811
    root, _panes, launched = store
    enable(root, disk)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _st(root, "--pool", "pause") == cli.OK and spawn(root) == cli.OK
    assert _st(root, "--pool", "resume") == cli.OK
    with monkeypatch.context() as patch:
        def crash(*a, **k):
            raise OSError("host went away")
        patch.setattr(eph, "trust_surface_refusal", crash)
        _st(root, "--drain")
    (crashed,) = eph.live(root)
    first = Path(crashed["scratch_tmpdir"])
    assert crashed["state"] == eph.LAUNCHING and first.is_dir() and not launched
    # Even a folder that looks busy goes: its record is replaced, so nothing would name it again.
    monkeypatch.setattr(js.event_cleanup, "in_use", lambda _p: True)
    eph.write(root, dict(crashed, relaunch=dict(crashed["relaunch"], not_before=None)))
    _st(root, "--drain")
    (again,) = eph.live(root)
    assert launched and again["state"] == eph.LIVE and not first.exists()
    assert set(disk.iterdir()) == {Path(again["scratch_tmpdir"])}


def test_stop_keeps_the_evidence_two_days(store, disk):  # noqa: F811
    root, _panes, _launched = store
    enable(root, disk)
    assert spawn(root) == cli.OK
    (rec,) = eph.records(root)
    folder = fill(rec)
    assert _st(root, "--stop", rec["name"]) == cli.OK
    ended = eph.read(root, rec["name"])
    assert ended["scratch_teardown"] == "kept (evidence of an unfinished job)" and folder.is_dir()
    assert ended["scratch_bytes"] >= 2 * 65536
    assert sweep(root) == [] and folder.is_dir()
    (row,) = sweep(root, later=js.KEEP_S + 60)
    assert row["result"] == "removed" and not list(disk.iterdir())


# --- the end of a job -----------------------------------------------------------

@pytest.mark.parametrize("verdict", ["done", "approve", "request-changes"])
def test_normal_end_measures_then_removes_everything(tmp_path, disk, monkeypatch, verdict):
    rec = reserve(tmp_path, disk)
    fill(rec)
    eph.make_job_tmpdir(rec)
    (eph.job_tmpdir(rec) / "pytest").write_bytes(b"x" * 65536)
    finish(tmp_path, rec, verdict)
    ended = teardown(tmp_path, rec, monkeypatch)
    assert ended["scratch_teardown"] == ended["tmpdir_teardown"] == "removed"
    # Both folders count, and the number was taken before they went.
    assert 3 * 65536 <= ended["scratch_bytes"] < 2**20
    assert not list(disk.iterdir()) and not eph.job_tmpdir(rec).exists()
    assert sweep(tmp_path) == []


def test_failed_job_keeps_its_folder_for_two_days(tmp_path, disk, monkeypatch):
    rec = reserve(tmp_path, disk)
    folder = fill(rec)
    finish(tmp_path, rec, "failed")
    assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"].startswith("kept (evidence")
    assert sweep(tmp_path) == [] and folder.is_dir()
    assert sweep(tmp_path, later=js.KEEP_S + 60)[0]["result"] == "removed" and not list(disk.iterdir())


def test_the_record_stays_in_reach_of_the_sweep_while_its_folder_exists(tmp_path, disk, monkeypatch):
    """Records are archived after one day, and the evidence stays for two."""
    import time
    from shantytown import ephemeral_archive
    monkeypatch.setattr(ephemeral_archive, "result_event_delivered", lambda *_: True)
    rec = reserve(tmp_path, disk, job="review")
    fill(rec)
    finish(tmp_path, rec, "failed")
    teardown(tmp_path, rec, monkeypatch)
    later = time.time() + js.KEEP_S + 60

    def reason():
        ended = dict(eph.read(tmp_path, NAME), workspace=None)     # its worktree is gone
        return ephemeral_archive.keep_reason(tmp_path, ended, later)
    assert reason() == "scratch folder still on disk"
    assert sweep(tmp_path, later=js.KEEP_S + 60)[0]["result"] == "removed"
    assert reason() is None


def test_failed_launch_has_no_evidence_to_keep(tmp_path, disk, monkeypatch):
    rec = reserve(tmp_path, disk, turns=0, delivery=dict(state="failed"))
    finish(tmp_path, rec, "failed")
    assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"] == "removed"
    assert not list(disk.iterdir())


def test_folder_in_use_stays_until_it_is_free(tmp_path, disk, monkeypatch):
    monkeypatch.setattr(js.event_cleanup, "in_use", REAL_IN_USE)
    rec = reserve(tmp_path, disk)
    folder = fill(rec)
    finish(tmp_path, rec)
    with (folder / "tmp.file").open():
        assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"] == "kept (in use)"
        assert sweep(tmp_path, busy=REAL_IN_USE)[0]["result"] == "kept: in use"
    assert folder.is_dir()
    (row,) = sweep(tmp_path, later=js.RETRY_S + 60)
    assert row["result"] == "removed" and row["bytes"] >= 2 * 65536 and not list(disk.iterdir())
    assert sweep(tmp_path, later=3 * js.RETRY_S) == []


def test_live_session_keeps_the_folder(tmp_path, disk, monkeypatch, home):
    rec = reserve(tmp_path, disk)
    folder, session = fill(rec), str(uuid.uuid4())
    project = home / "projects" / _claude_project_dir(rec["workspace"])
    project.mkdir(parents=True)
    (project / f"{session}.jsonl").write_text("{}\n")
    stat = Path(f"/proc/{os.getpid()}/stat")
    start = stat.read_text().rsplit(")", 1)[1].split()[19] if stat.exists() else None
    (home / "sessions" / "1.json").write_text(json.dumps(
        dict(pid=os.getpid(), procStart=start, sessionId=session)))
    finish(tmp_path, rec)
    assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"] == "kept (its session is live)"
    assert folder.is_dir()


@pytest.mark.parametrize("where", ["scratchpad", "TMPDIR"])
def test_git_work_found_nowhere_else_stays(tmp_path, disk, monkeypatch, where):
    rec = reserve(tmp_path, disk)
    folder = fill(rec)
    repo = (next(folder.glob("claude-*")) if where == "scratchpad" else folder) / "clone"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "new").write_text("x")
    finish(tmp_path, rec)
    assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"].startswith("kept (git work: uncommitted")
    assert sweep(tmp_path)[0]["result"].startswith("kept: git work") and (repo / "new").exists()


def test_folder_named_in_the_result_stays_but_its_short_twin_does_not_count(tmp_path, disk, monkeypatch):
    rec = reserve(tmp_path, disk)
    folder = fill(rec)
    finish(tmp_path, rec, reason=f"see {folder}/tmp.file")
    assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"] == "kept (the job result names it)"
    other = reserve(tmp_path, disk, name="eph-task-bbbbbb")
    # The short folder in /tmp has the same last part and is always removed.
    finish(tmp_path, other, reason=f"see {eph.job_tmpdir(other)}/pytest")
    assert teardown(tmp_path, other, monkeypatch)["scratch_teardown"] == "removed"


@pytest.mark.parametrize("fault", ["mount", "replaced", "link"])
def test_uncertain_folder_is_never_touched(tmp_path, disk, monkeypatch, fault):
    rec = reserve(tmp_path, disk)
    folder = fill(rec)
    if fault == "mount":
        table = tmp_path / "mountinfo"
        table.write_text(f"42 1 8:1 /source {folder}/claude-{os.getuid()} rw - ext4 /dev/test rw\n")
        monkeypatch.setattr(job_tmp, "_MOUNTINFO", table)
    else:
        moved = folder.rename(tmp_path / "moved")
        if fault == "link":
            folder.symlink_to(moved)
        else:
            folder.mkdir(mode=0o700)
            (folder / "tmp.file").touch()
    finish(tmp_path, rec)
    assert teardown(tmp_path, rec, monkeypatch)["scratch_teardown"].startswith("kept (")
    assert (folder / "tmp.file").exists()


def test_the_record_decides_after_the_setting_is_gone(tmp_path, disk, monkeypatch):
    """Both the removal and the sweep read the record, never the configuration of today."""
    rec = reserve(tmp_path, disk)
    fill(rec)
    unknown = disk / "stj-0000000000000000"
    unknown.mkdir(mode=0o700)
    finish(tmp_path, rec, "blocked")
    teardown(tmp_path, rec, monkeypatch)
    assert sweep(tmp_path, later=js.KEEP_S + 60)[0]["result"] == "removed"
    assert list(disk.iterdir()) == [unknown]     # a folder that no record names stays


def test_off_pass_is_silent_about_records_it_has_no_business_with(tmp_path, disk, monkeypatch, capsys):
    """The pass that reads ended jobs reports a damaged record; a second line for it is noise."""
    for name in (NAME, "eph-task-bbbbbb"):
        rec = reserve(tmp_path, disk, name=name)
        finish(tmp_path, rec, "failed")
        teardown(tmp_path, rec, monkeypatch)
    eph.record_path(tmp_path, NAME).write_text("{")
    capsys.readouterr()
    (row,) = sweep(tmp_path, later=js.KEEP_S + 60)
    assert row["name"] == "eph-task-bbbbbb" and row["result"] == "removed"
    assert capsys.readouterr() == ("", "")
    assert len(list(disk.glob("stj-*"))) == 1       # the unreadable record keeps its folder


# --- the number -----------------------------------------------------------------

def test_measurement_is_bounded_and_never_replaced(tmp_path, disk, monkeypatch):
    rec = reserve(tmp_path, disk)
    fill(rec)
    timeouts = []

    def slow(cmd, *, timeout, **kw):
        timeouts.append(timeout)
        raise subprocess.TimeoutExpired(cmd, timeout)
    with monkeypatch.context() as patch:
        patch.setattr(js.subprocess, "run", slow)
        js.measure_end(tmp_path, rec)
    assert eph.read(tmp_path, NAME)["scratch_bytes"] == "unknown" and max(timeouts) <= js.END_USAGE_S
    # A teardown that died and is run again must not measure what is left.
    js.measure_end(tmp_path, rec)
    assert eph.read(tmp_path, NAME)["scratch_bytes"] == "unknown"


def test_a_fallback_job_is_measured_in_tmp(tmp_path, home):
    rec = reserve(tmp_path, tmp_path / "missing", worktree_of=str(tmp_path))
    session = str(uuid.uuid4())
    project = home / "projects" / _claude_project_dir(rec["workspace"])
    project.mkdir(parents=True)
    (project / f"{session}.jsonl").write_text("{}\n")
    folder = js.base() / js.folder_name(session)
    folder.mkdir(parents=True)
    (folder / "blob").write_bytes(b"x" * 65536)
    js.measure_end(tmp_path, rec)
    assert 65536 <= eph.read(tmp_path, NAME)["scratch_bytes"] < 2**20


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_no_number_for_an_unplaced_claude_or_any_codex_job(tmp_path, disk, monkeypatch, harness):
    rec = reserve(tmp_path, disk, "all" if harness == "codex" else 0, harness=harness)
    finish(tmp_path, rec, "failed")
    ended = teardown(tmp_path, rec, monkeypatch)
    assert "scratch_bytes" not in ended
    # A Codex job's folder goes at once whatever the verdict, as before.
    assert ended.get("scratch_teardown") == ("removed" if harness == "codex" else None)


# --- processes that outlive the job ---------------------------------------------

@pytest.mark.parametrize("value,stays", [("own", False), ("/operator/tmp", True)])
def test_controller_processes_do_not_inherit_the_jobs_folder(tmp_path, disk, monkeypatch, value, stays):
    rec = reserve(tmp_path, disk, controller_runtime_env=dict.fromkeys(eph._CONTROLLER_RUNTIME_KEYS))
    value = rec["scratch_tmpdir"] if value == "own" else value
    monkeypatch.setenv("TMPDIR", value)
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", value)
    started = []
    monkeypatch.setattr(eph.subprocess, "Popen", lambda argv, **kw: started.append(kw["env"]))
    eph.detached_teardown(tmp_path, NAME)
    for env in (started[0], eph._drain_environment(tmp_path, NAME)):
        assert [env.get(key) for key in job_tmp.CLAUDE_KEYS] == ([value] * 2 if stays else [None] * 2)
