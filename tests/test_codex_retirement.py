import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import codex_retirement as retirement
from shantytown import cli, config, ephemeral as eph, codex_daemon, ephemeral_codex_retention as retention
from shantytown import submission_trace_retention as traces


pytestmark = pytest.mark.linux_only("Linux runtime custody checks")


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert Path.home() == tmp_path
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setattr(cli, "_spawn_reap_pass", lambda *a, **kw: 0)
    monkeypatch.setattr(cli, "_panes", lambda a: None)
    monkeypatch.setattr(traces, "pane_snapshot", lambda _: lambda name: False)
    monkeypatch.setattr(retention, "readers", retention.Readers)
    return SimpleNamespace(root=tmp_path)


def job(fleet, i, age=3600, **fields):
    name = f"eph-task-{i:06d}"
    home = codex_daemon.runtime_home(name)
    assert home.is_relative_to(fleet.root)
    identity = dict(name=name)
    retirement.reserve(identity)
    sessions = fleet.root / "state" / name
    sessions.mkdir(parents=True)
    (sessions / "rollout").write_text("saved")
    (home / "sessions").symlink_to(sessions)
    then = time.time() - age
    rec = dict(name=name, harness="codex", job="task", state=eph.DONE,
               result=dict(cause="report", summary="finished", verdict="done", at=then),
               ended_at=then, torn_down_at=then, runtime_report_saved=True,
               runtime_home=identity["runtime_home"])
    rec.update(fields)
    eph.write(fleet.root, rec)
    return home


def test_twenty_ended_jobs(fleet):
    ended = [job(fleet, i) for i in range(20)]
    live = job(fleet, 20, state=eph.LIVE)
    recent = job(fleet, 21, age=1)
    crew = live.parent / "standing"
    crew.mkdir()
    cli._spawn_reap(fleet, quiet=True)
    assert set(live.parent.glob("eph-*")) == {live, recent}
    assert crew.is_dir()
    assert all((fleet.root / "state" / p.name / "rollout").read_text() == "saved" for p in ended)


@pytest.mark.parametrize("fields", [
    {"state": eph.ENDING}, {"state": eph.LAUNCHING}, {"runtime_report_saved": False},
    {"report_evidence": {"state": "unknown"}}, {"result": None}, {"runtime_home": None},
    {"torn_down_at": None}, {"harness": "claude"}, {"terminal_release": {}},
])
def test_incomplete(fleet, fields):
    home = job(fleet, 0, **fields)
    cli._spawn_reap(fleet)
    assert (home / "sessions").is_symlink()


@pytest.mark.parametrize("reason", ["pane", "unknown", "process", "busy", "card", "dry", "off"])
def test_protected(fleet, reason, monkeypatch):
    home = job(fleet, 0)
    if reason in ("pane", "unknown"):
        monkeypatch.setattr(traces, "pane_snapshot", lambda _: lambda name: True if reason == "pane" else None)
    if reason == "process":
        monkeypatch.setattr(retention, "readers", lambda: retention.Readers(agents=[home.name]))
    if reason == "busy":
        monkeypatch.setattr(retention, "readers", lambda: retention.Readers([str(home / "cache")]))
    if reason == "card":
        (fleet.root / "crew").mkdir()
        (fleet.root / "crew" / f"{home.name}.json").touch()
    if reason == "off":
        (fleet.root / "shantytown.toml").write_text("[ephemeral]\nruntime_grace_minutes=0")
    cli._spawn_reap(fleet, dry_run=reason == "dry")
    assert (home / "sessions").is_symlink()


def test_replaced_and_linked(fleet):
    replaced, linked, local, valid = [job(fleet, i) for i in range(4)]
    for home in (replaced, linked):
        old = home.rename(fleet.root / home.name)
        if home == linked:
            home.symlink_to(old)
        else:
            home.mkdir()
            (home / "sessions").symlink_to((old / "sessions").resolve())
    (local / "sessions").unlink()
    (local / "sessions").mkdir()
    (local / "sessions" / "only-copy").touch()
    (valid / "cache").symlink_to(local)
    cli._spawn_reap(fleet)
    assert not valid.exists()
    assert linked.is_symlink() and replaced.is_dir()
    assert (linked / "sessions").is_symlink()
    assert (local / "sessions" / "only-copy").exists()


def test_warning_even_when_quiet(fleet, monkeypatch, capsys):
    def run(used):
        monkeypatch.setattr(retirement.shutil, "disk_usage", lambda _: SimpleNamespace(used=used, total=100))
        cli._spawn_reap(fleet, quiet=True)
        return capsys.readouterr().err

    (fleet.root / "shantytown.toml").write_text("[ephemeral]\nruntime_warn_percent=65")
    assert "Codex runtime" not in run(64)
    assert "65.0% used" in run(65)
    assert "usage UNKNOWN" in run(-1)


@pytest.mark.parametrize("value", ["0", "101", "true", "0.5"])
def test_bad_threshold(fleet, value):
    (fleet.root / "shantytown.toml").write_text(f"[ephemeral]\nruntime_warn_percent={value}")
    with pytest.raises(config.ConfigError, match="runtime_warn_percent"):
        config.load(fleet.root)


@pytest.mark.parametrize("fail", [True, False])
def test_report_delivery_before_teardown(fleet, monkeypatch, fail):
    from shantytown import job_usage, publication_receipt

    monkeypatch.setattr(job_usage, "collect", lambda *a, **kw: {})
    monkeypatch.setattr(publication_receipt, "merge", lambda *a: None)
    home = job(fleet, 0, state=eph.LIVE, result=None, runtime_report_saved=False,
               item="example", spawned_by="author", administrator="manager",
               started_at=time.time() - 4000, repo="org/project", pr=None)

    def comment(*args):
        if fail:
            raise OSError("delivery failed")

    now = time.time() - 3600
    _, problems = eph.finish(fleet.root, home.name, "done", "finished", "report",
                             persist_event=lambda **kw: None, comment=comment,
                             schedule_teardown=lambda name: None, now=now)
    assert bool(problems) == fail
    eph.teardown(fleet.root, home.name, kill_session=lambda _: None, now=now + 1)
    cli._spawn_reap(fleet)
    assert home.exists() == fail


def test_unknown_census_and_oversized_tree(fleet, monkeypatch):
    home = job(fleet, 0)
    with monkeypatch.context() as m:
        def unknown():
            raise retention.Refused("incomplete census")
        m.setattr(retention, "readers", unknown)
        cli._spawn_reap(fleet)
    assert home.exists()
    monkeypatch.setattr(retirement, "MAX_ENTRIES", 1)
    cli._spawn_reap(fleet)
    assert (home / "sessions").is_symlink()
    assert list(home.glob(".launch-*"))


def test_batch_limit_and_marker(fleet, monkeypatch):
    homes = [job(fleet, i) for i in range(4)]
    monkeypatch.setattr(retirement, "BATCH", 2)
    cli._spawn_reap(fleet)
    left = [home for home in homes if home.exists()]
    assert len(left) == 2
    next(left[0].glob(".launch-*")).rmdir()
    cli._spawn_reap(fleet)
    assert left[0].exists() and not left[1].exists()


def test_symlink_parent_and_dangling_session(fleet):
    home = job(fleet, 0)
    moved = home.parent.rename(fleet.root / "moved")
    home.parent.symlink_to(moved)
    cli._spawn_reap(fleet)
    assert home.is_dir()
    home.parent.unlink()
    moved.rename(home.parent)
    (home / "sessions").unlink()
    (home / "sessions").symlink_to(fleet.root / "missing")
    cli._spawn_reap(fleet)
    assert (home / "sessions").is_symlink()


@pytest.mark.parametrize("holder", ["file", "pane"])
def test_late_holder(fleet, monkeypatch, holder):
    first, later = [job(fleet, i) for i in range(2)]
    sentinel = later / "busy"
    sentinel.write_text("live")
    monkeypatch.setattr(retirement.random, "sample", lambda *_: [first, later])

    def readers():
        return retention.Readers([str(sentinel)] if holder == "file" and not first.exists() else [])

    def snapshot(_):
        active = holder == "pane" and not first.exists()
        return lambda name: active and name == "st-" + later.name

    monkeypatch.setattr(retention, "readers", readers)
    monkeypatch.setattr(traces, "pane_snapshot", snapshot)
    cli._spawn_reap(fleet)
    assert not first.exists()
    assert sentinel.read_text() == "live"


@pytest.mark.parametrize("race", ["replacement", "moved_open"])
def test_directory_rename(fleet, monkeypatch, race):
    import os

    home = job(fleet, 0)
    (home / "cache").mkdir(mode=0o700)
    (home / "cache" / "original").write_text("original")
    incoming = fleet.root / "incoming"
    incoming.mkdir(mode=0o700)
    (incoming / "sentinel").write_text("uninspected")
    outside = fleet.root / "outside"
    walk = retirement._walk
    visits = 0

    def racing_walk(fd, *args, **kwargs):
        nonlocal visits
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.name == "cache":
            visits += 1
            if visits == 2 and race == "moved_open":
                path.rename(outside)
        result = walk(fd, *args, **kwargs)
        if path.name == home.name and visits == 1 and race == "replacement":
            (path / "cache").rename(outside)
            incoming.rename(path / "cache")
        return result

    monkeypatch.setattr(retirement, "_walk", racing_walk)
    cli._spawn_reap(fleet)
    assert (outside / "original").read_text() == "original"
    if race == "replacement":
        assert (home / "cache" / "sentinel").read_text() == "uninspected"
    assert (home / "sessions").is_symlink()


@pytest.mark.parametrize("reference", ["original", "isolated", "unknown"])
def test_custody_after_isolation(fleet, monkeypatch, reference):
    import fcntl
    import os

    home = job(fleet, 0)
    sentinel = home / "cache"
    sentinel.write_text("held")
    observed = []

    def readers():
        if home.exists():
            return retention.Readers()
        isolated, = home.parent.glob(f".retiring-*/{home.name}")
        observed.append(isolated)
        fd = os.open(home.parent, os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        if reference == "unknown":
            raise retention.Refused("lost process evidence")
        path = home if reference == "original" else isolated
        return retention.Readers([str(path / "cache")])

    monkeypatch.setattr(retention, "readers", readers)
    cli._spawn_reap(fleet)
    assert len(observed) == 1
    assert sentinel.read_text() == "held"
    assert not list(home.parent.glob(".retiring-*"))
