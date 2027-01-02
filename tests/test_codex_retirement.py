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
    runtime = tmp_path / "run"
    for directory in (runtime, runtime / "shantytown", runtime / "shantytown/codex"):
        directory.mkdir(mode=0o700)
    monkeypatch.setattr(cli, "_spawn_reap_pass", lambda *a, **kw: ([], []))
    monkeypatch.setattr(cli, "_spawn_reclaim", lambda *a, **kw: ([], []))
    monkeypatch.setattr(cli, "_panes", lambda a: None)
    monkeypatch.setattr(traces, "pane_snapshot", lambda _: lambda name: False)
    monkeypatch.setattr(retention, "readers", retention.Readers)
    return SimpleNamespace(root=tmp_path)


def job(fleet, i, age=3600, **fields):
    name = f"eph-task-{i:06d}"
    home = codex_daemon.runtime_home(name)
    assert home.is_relative_to(fleet.root)
    # Model an already tracked launch so the old reaper would accept it.
    home.mkdir(mode=0o700, parents=True)
    token = "a" * 32
    (home / (".launch-" + token)).mkdir(mode=0o700)
    info = home.stat()
    sessions = fleet.root / "state" / name
    sessions.mkdir(parents=True)
    (sessions / "rollout").write_text("saved")
    (home / "sessions").symlink_to(sessions)
    then = time.time() - age
    rec = dict(name=name, harness="codex", job="task", state=eph.DONE,
               result=dict(cause="report", summary="finished", verdict="done", at=then),
               ended_at=then, torn_down_at=then, runtime_report_saved=True,
               runtime_home=[str(home), info.st_dev, info.st_ino, token])
    rec.update(fields)
    eph.write(fleet.root, rec)
    return home


@pytest.mark.parametrize("minutes", [0, 1, 15])
def test_reap_never_mutates_runtime_homes(fleet, minutes, monkeypatch, capsys):
    (fleet.root / "shantytown.toml").write_text(
        f"[ephemeral]\nruntime_grace_minutes={minutes}\nruntime_warn_percent=80")
    monkeypatch.setattr(retirement.shutil, "disk_usage",
                        lambda _: SimpleNamespace(used=95, total=100))
    ended = [job(fleet, i) for i in range(20)]
    live = job(fleet, 20, state=eph.LIVE)
    job(fleet, 21, age=1)
    parent = live.parent
    (parent / "standing").mkdir()
    (parent / "eph-task-999999").mkdir()
    cache = ended[0] / "cache"
    cache.mkdir(mode=0o700)
    sentinel = cache / "sentinel"
    sentinel.write_text("held")
    original = ended[1].rename(fleet.root / "original")
    ended[1].mkdir(mode=0o700)
    (ended[1] / "replacement").touch()

    def snapshot():
        # Parent ctime also catches a temporary move followed by rollback.
        result = {}
        for path in (parent, *parent.rglob("*")):
            info = path.lstat()
            result[path] = info.st_ino, info.st_ctime_ns
        return result

    before = snapshot()
    with sentinel.open() as holder:
        cli._spawn_reap(fleet, quiet=True)
        assert holder.read() == "held"
    assert "95.0% used" in capsys.readouterr().err
    assert snapshot() == before
    assert (original / "sessions" / "rollout").read_text() == "saved"
    assert all((fleet.root / "state" / p.name / "rollout").read_text() == "saved" for p in ended)


@pytest.mark.parametrize("reclaim", [True, False])          # False: a tend pass
def test_warning_even_when_quiet(fleet, monkeypatch, capsys, reclaim):
    def run(used):
        monkeypatch.setattr(retirement.shutil, "disk_usage", lambda _: SimpleNamespace(used=used, total=100))
        cli._spawn_reap(fleet, quiet=True, reclaim=reclaim)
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
