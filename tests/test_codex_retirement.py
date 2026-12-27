import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import codex_retirement as retirement
from shantytown import cli, config, ephemeral as eph, codex_daemon, event_cleanup
from shantytown import submission_trace_retention as traces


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
    monkeypatch.setattr(retirement, "_owners", lambda: set())
    monkeypatch.setattr(event_cleanup, "in_use", lambda path: False)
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
        monkeypatch.setattr(retirement, "_owners", lambda: {home.name})
    if reason == "busy":
        monkeypatch.setattr(event_cleanup, "in_use", lambda path: None)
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
