"""Shared tool caches go only below floor + margin, and never while their tool runs."""
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import config, tool_caches as tc
from shantytown.disk import GB


class Host:
    """A fake host: pgrep answers per pattern, go and uv record what they were asked."""

    def __init__(self, tmp, *, live=(), pgrep_fails=False):
        self.tmp, self.live, self.pgrep_fails = tmp, set(live), pgrep_fails
        self.calls = []
        self.gocache = tmp / "go-build"
        self.uvcache = tmp / "uv"
        self.gocache.mkdir()
        self.uvcache.mkdir()

    def __call__(self, cmd, **_kw):
        self.calls.append(cmd)
        name = Path(cmd[0]).name
        if name == "pgrep":
            if self.pgrep_fails:
                return SimpleNamespace(returncode=3, stdout="", stderr="")
            return SimpleNamespace(returncode=0 if cmd[2] in self.live else 1, stdout="", stderr="")
        if name == "du":
            return SimpleNamespace(returncode=0, stdout=f"2048\t{cmd[2]}\n", stderr="")
        if cmd[1:] == ["env", "GOCACHE"]:
            return SimpleNamespace(returncode=0, stdout=f"{self.gocache}\n", stderr="")
        if cmd[1:] == ["cache", "dir"]:
            return SimpleNamespace(returncode=0, stdout=f"{self.uvcache}\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def ran(self, *action):
        return [c for c in self.calls if tuple(c[1:]) == action]


def usage(free_gb):
    return lambda _path: SimpleNamespace(free=free_gb * GB, total=200 * GB)


def policy(tmp, margin=15, floor=25):
    return SimpleNamespace(tool_cache_margin_gb=margin, disk_floor_gb=floor, disk_path=str(tmp))


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setattr(tc.shutil, "which", lambda name: f"/usr/bin/{name}")


def temp_tree(tmp, now):
    root = tmp / "T"
    old = root / "pytest-of-u" / "pytest-1"
    new = root / "pytest-of-u" / "pytest-2"
    dp_old, dp_new = root / "dp-integration-1", root / "dp-integration-2"
    for folder in (old, new, dp_old, dp_new):
        (folder / "sub").mkdir(parents=True)
        (folder / "sub" / "f").write_text("x")
    for folder in (old, dp_old):
        for p in (folder, folder / "sub", folder / "sub" / "f"):
            os.utime(p, (now - 2 * 3600, now - 2 * 3600))
    # A fresh file deep inside makes an old folder recent.
    (root / "pytest-of-u" / "pytest-current").symlink_to(new)
    return root, old, new, dp_old, dp_new


def sweep(tmp, host, *, free_gb=30, margin=15, now=None, **kw):
    lines = []
    out = tc.sweep(tmp / "st", policy(tmp, margin), run=host, usage=usage(free_gb),
                   log=lines.append, now=now, user="u", tmp=kw.pop("tmp_root", tmp / "T"), **kw)
    return out, lines


def test_off_unless_a_margin_is_set(tmp_path, tools):
    host = Host(tmp_path)
    out, _ = sweep(tmp_path, host, margin=0, free_gb=1)
    assert out == [] and host.calls == []


def test_above_floor_plus_margin_touches_nothing(tmp_path, tools):
    host = Host(tmp_path)
    out, _ = sweep(tmp_path, host, free_gb=40)
    assert out == [] and host.calls == []


def test_below_margin_runs_each_step_and_logs_path_size_and_free(tmp_path, tools):
    import time
    now = time.time()
    root, old, new, dp_old, dp_new = temp_tree(tmp_path, now)
    host = Host(tmp_path)
    out, lines = sweep(tmp_path, host, now=now)
    assert host.ran("clean", "-cache") and host.ran("cache", "prune")
    assert not host.ran("cache", "clean")
    assert not old.exists() and not dp_old.exists()
    assert new.exists() and dp_new.exists()
    assert (root / "pytest-of-u" / "pytest-current").is_symlink()
    assert any(f"{tmp_path / 'go-build'} 0.00 GiB before clean -cache" in l for l in lines)
    assert any(str(old) in l and "before removal" in l for l in lines)
    assert sum("GiB free" in l for l in lines) >= 4
    assert out == lines


def test_recent_change_inside_an_old_folder_keeps_it(tmp_path, tools):
    import time
    now = time.time()
    root, old, *_ = temp_tree(tmp_path, now)
    (old / "sub" / "fresh").write_text("y")
    sweep(tmp_path, Host(tmp_path), now=now)
    assert old.exists()


@pytest.mark.parametrize("pattern, action", [(tc.GO_BUILD, ("clean", "-cache")),
                                             (tc.UV_RUN, ("cache", "prune"))])
def test_a_live_tool_means_its_cache_step_is_skipped(tmp_path, tools, pattern, action):
    host = Host(tmp_path, live={pattern})
    _, lines = sweep(tmp_path, host)
    assert not host.ran(*action)
    assert any("skipped" in l and "is live" in l for l in lines)


def test_a_live_pytest_keeps_pytest_temp_and_a_live_go_test_keeps_dp_temp(tmp_path, tools):
    import time
    now = time.time()
    _, old, _, dp_old, _ = temp_tree(tmp_path, now)
    host = Host(tmp_path, live={tc.PYTEST, tc.GO_TEST})
    _, lines = sweep(tmp_path, host, now=now)
    assert old.exists() and dp_old.exists()
    assert sum("is live" in l for l in lines) == 2


def test_a_process_check_without_an_answer_counts_as_live(tmp_path, tools):
    import time
    now = time.time()
    _, old, _, dp_old, _ = temp_tree(tmp_path, now)
    host = Host(tmp_path, pgrep_fails=True)
    _, lines = sweep(tmp_path, host, now=now)
    assert not host.ran("clean", "-cache") and not host.ran("cache", "prune")
    assert old.exists() and dp_old.exists()
    assert sum("cannot tell" in l for l in lines) == 4


def test_live_reads_pgrep_exit_codes():
    def run(code):
        return lambda *a, **k: SimpleNamespace(returncode=code)
    assert tc.live("x", run=run(0)) == tc.LIVE
    assert tc.live("x", run=run(1)) == tc.NONE
    assert tc.live("x", run=run(2)) == tc.UNKNOWN

    def missing(*a, **k):
        raise FileNotFoundError("pgrep")
    assert tc.live("x", run=missing) == tc.UNKNOWN


def test_live_patterns_match_the_tools_they_guard():
    import re
    assert re.search(tc.GO_BUILD, "/opt/homebrew/bin/go test ./...")
    assert re.search(tc.GO_BUILD, "go build")
    assert not re.search(tc.GO_BUILD, "gopls serve")
    assert re.search(tc.UV_RUN, "uv run --no-project python -m pytest")
    assert not re.search(tc.UV_RUN, "uv cache prune")
    assert re.search(tc.GO_TEST, "/var/folders/x/integration.test -test.v")


def test_a_missing_tool_is_skipped_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(tc.shutil, "which", lambda name: None)
    host = Host(tmp_path)
    _, lines = sweep(tmp_path, host)
    assert "go: skipped, go not installed" in lines
    assert "uv: skipped, uv not installed" in lines


def test_one_pass_per_interval(tmp_path, tools):
    host = Host(tmp_path)
    sweep(tmp_path, host, now=1_000_000.0)
    first = len(host.calls)
    sweep(tmp_path, host, now=1_000_000.0 + 60)
    assert len(host.calls) == first
    sweep(tmp_path, host, now=1_000_000.0 + tc.INTERVAL_S + 1)
    assert len(host.calls) > first


def test_temp_root_on_macos_is_the_user_temp_dir():
    run = lambda *a, **k: SimpleNamespace(returncode=0, stdout="/var/folders/a/T/\n")
    assert tc.temp_root(run=run, platform="darwin") == Path("/var/folders/a/T/")
    failed = lambda *a, **k: SimpleNamespace(returncode=1, stdout="")
    assert tc.temp_root(run=failed, platform="darwin") is None
    assert tc.temp_root(platform="linux") == Path("/tmp")


def test_config_margin_is_off_by_default_and_validated(tmp_path):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\n")
    assert config.load(tmp_path).ephemeral.tool_cache_margin_gb == 0
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\ntool_cache_margin_gb = 15\n")
    assert config.load(tmp_path).ephemeral.tool_cache_margin_gb == 15
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\ntool_cache_margin_gb = -1\n")
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)
