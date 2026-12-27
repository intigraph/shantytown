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


def policy(tmp, margin=15, floor=25, globs=("mytool-integration-*",), roots=()):
    return SimpleNamespace(tool_cache_margin_gb=margin, disk_floor_gb=floor, disk_path=str(tmp),
                           tool_cache_temp_globs=tuple(globs),
                           tool_cache_allowed_roots=tuple(str(r) for r in roots))


def age(path, now, hours=2):
    os.utime(path, (now - hours * 3600, now - hours * 3600), follow_symlinks=False)


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setattr(tc.shutil, "which", lambda name: f"/usr/bin/{name}")


def temp_tree(tmp, now):
    root = tmp / "T"
    old = root / "pytest-of-u" / "pytest-1"
    new = root / "pytest-of-u" / "pytest-2"
    dp_old, dp_new = root / "mytool-integration-1", root / "mytool-integration-2"
    for folder in (old, new, dp_old, dp_new):
        (folder / "sub").mkdir(parents=True)
        (folder / "sub" / "f").write_text("x")
    # Outside the pytest folder, old, and reachable only through the link below.
    target = tmp / "elsewhere"
    (target / "sub").mkdir(parents=True)
    (target / "sub" / "f").write_text("x")
    for folder in (old, dp_old, target):
        for p in (folder / "sub" / "f", folder / "sub", folder):
            age(p, now)
    # The link is old too, so only the link guard keeps it from the removal.
    link = root / "pytest-of-u" / "pytest-current"
    link.symlink_to(target)
    age(link, now)
    return root, old, new, dp_old, dp_new


def sweep(tmp, host, *, free_gb=30, margin=15, now=None, globs=("mytool-integration-*",), roots=(),
          **kw):
    lines = []
    out = tc.sweep(tmp / "st", policy(tmp, margin, globs=globs, roots=roots), run=host,
                   usage=usage(free_gb),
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
    assert (tmp_path / "elsewhere" / "sub" / "f").exists()
    assert not any("pytest-current" in l for l in lines)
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


def test_a_live_pytest_keeps_pytest_temp_and_a_live_test_run_keeps_configured_temp(tmp_path,
                                                                                    tools):
    import time
    now = time.time()
    _, old, _, dp_old, _ = temp_tree(tmp_path, now)
    host = Host(tmp_path, live={tc.PYTEST, tc.TEST_RUN})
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
    for shared in ("go install ./cmd/x", "go vet ./...", "go generate ./...",
                   "/Users/u/go/bin/gopls serve", "gopls"):
        assert re.search(tc.GO_BUILD, shared), shared
    assert not re.search(tc.GO_BUILD, "go env GOCACHE")
    assert re.search(tc.UV_RUN, "uv run --no-project python -m pytest")
    assert not re.search(tc.UV_RUN, "uv cache prune")
    assert re.search(tc.TEST_RUN, "/var/folders/x/integration.test -test.v")
    assert re.search(tc.TEST_RUN, "python -m pytest -q")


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


def test_no_configured_glob_means_no_other_tool_temp_is_touched(tmp_path, tools):
    import time
    now = time.time()
    _, old, _, dp_old, _ = temp_tree(tmp_path, now)
    _, lines = sweep(tmp_path, Host(tmp_path), now=now, globs=())
    assert not old.exists()      # pytest's own temp still goes
    assert dp_old.exists()
    assert not any("mytool-integration" in l for l in lines)


def test_allowed_roots_refuse_and_log_paths_outside_them(tmp_path, tools):
    import time
    now = time.time()
    root, old, _, dp_old, _ = temp_tree(tmp_path, now)
    host = Host(tmp_path)
    # Only the pytest folder is inside: go, uv and the configured temp are refused.
    _, lines = sweep(tmp_path, host, now=now, roots=[root / "pytest-of-u"])
    assert not host.ran("clean", "-cache") and not host.ran("cache", "prune")
    assert dp_old.exists()
    assert not old.exists()
    for refused in (tmp_path / "go-build", tmp_path / "uv", dp_old):
        assert f"refused {refused}, outside tool_cache_allowed_roots" in "\n".join(lines)


def test_allowed_roots_judge_the_resolved_path_not_the_spelling(tmp_path, tools):
    import time
    now = time.time()
    root, *_ = temp_tree(tmp_path, now)
    outside = tmp_path / "outside-go-build"
    outside.mkdir()
    host = Host(tmp_path)
    host.gocache = host.uvcache / "go-build"
    host.gocache.symlink_to(outside)      # spelled inside the root, lives outside it
    _, lines = sweep(tmp_path, host, now=now, roots=[tmp_path / "uv"])
    assert not host.ran("clean", "-cache")
    assert host.ran("cache", "prune")
    assert any(l.startswith("go: refused") for l in lines)


def test_a_planted_link_for_the_pytest_folder_is_not_followed(tmp_path, tools):
    import time
    now = time.time()
    victim = tmp_path / "victim" / "pytest-9"
    (victim / "sub").mkdir(parents=True)
    for p in (victim / "sub", victim):
        age(p, now)
    root = tmp_path / "T"
    root.mkdir()
    (root / "pytest-of-u").symlink_to(tmp_path / "victim")
    _, lines = sweep(tmp_path, Host(tmp_path), now=now, globs=())
    assert victim.exists()
    assert any("is a link or not owned by u" in l for l in lines)


def test_a_pytest_folder_owned_by_another_user_is_left_alone(tmp_path, tools):
    import time
    now = time.time()
    _, old, *_ = temp_tree(tmp_path, now)
    _, lines = sweep(tmp_path, Host(tmp_path), now=now, globs=(), uid=os.getuid() + 1)
    assert old.exists()
    assert any("not owned by u" in l for l in lines)


@pytest.mark.parametrize("key, value", [
    ("tool_cache_temp_globs", '["/tmp/x-*"]'), ("tool_cache_temp_globs", '["../x-*"]'),
    ("tool_cache_temp_globs", '"x-*"'), ("tool_cache_allowed_roots", '["relative"]'),
    ("tool_cache_allowed_roots", '"/abs"')])
def test_config_lists_refuse_paths_that_leave_their_bounds(tmp_path, key, value):
    (tmp_path / "shantytown.toml").write_text(f"[ephemeral]\n{key} = {value}\n")
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)


def test_config_lists_default_empty_and_load(tmp_path):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\n")
    eph = config.load(tmp_path).ephemeral
    assert eph.tool_cache_temp_globs == () and eph.tool_cache_allowed_roots == ()
    (tmp_path / "shantytown.toml").write_text(
        '[ephemeral]\ntool_cache_temp_globs = ["mytool-*"]\n'
        'tool_cache_allowed_roots = ["/Users/u/workspace"]\n')
    eph = config.load(tmp_path).ephemeral
    assert eph.tool_cache_temp_globs == ("mytool-*",)
    assert eph.tool_cache_allowed_roots == ("/Users/u/workspace",)


@pytest.fixture
def cleaner(tmp_path, monkeypatch):
    """Records each cleaning step instead of running it; the temp root is the test's."""
    called = []
    monkeypatch.setattr(tc.Pass, "tool", lambda self, step, *a: called.append(step))
    monkeypatch.setattr(tc.Pass, "temp", lambda self, step, *a: called.append(step))
    monkeypatch.setattr(tc, "temp_root", lambda **_: tmp_path / "T")
    return called


def entry_points(tmp_path, monkeypatch):
    from shantytown import cli, ephemeral as eph, fleet_storage, job_scratch
    monkeypatch.setattr(fleet_storage, "event", lambda *a, **k: None)
    monkeypatch.setattr(eph, "reap_ended", lambda *a, **k: [])
    monkeypatch.setattr(job_scratch, "sweep", lambda *a, **k: [])
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, **_: lambda *x: None)
    pol = lambda: config.load(tmp_path).ephemeral
    return {"job end": lambda: eph._storage_job_end(tmp_path),
            "pressure reap": lambda: cli._pressure_reap(SimpleNamespace(root=tmp_path), pol())}


@pytest.mark.parametrize("entry", ["job end", "pressure reap"])
@pytest.mark.parametrize("margin, free_gb, expect", [(0, 1, False), (None, 1, False),
                                                     (15, 30, True), (15, 50, False)])
def test_job_end_and_pressure_reap_call_the_cleaner_only_when_due(
        tmp_path, monkeypatch, cleaner, entry, margin, free_gb, expect):
    body = "[ephemeral]\ndisk_floor_gb = 25\n" f'disk_path = "{tmp_path}"\n'
    if margin is not None:
        body += f"tool_cache_margin_gb = {margin}\n"
    (tmp_path / "shantytown.toml").write_text(body)
    monkeypatch.setattr(tc.shutil, "disk_usage", usage(free_gb))
    entry_points(tmp_path, monkeypatch)[entry]()
    assert bool(cleaner) is expect, cleaner
    assert (tmp_path / "storage" / "tool-caches-at").exists() is expect


def test_a_glob_with_a_slash_does_not_walk_a_planted_link(tmp_path, tools):
    import time
    now = time.time()
    root, *_ = temp_tree(tmp_path, now)
    # Outside the temp root, old, and reachable only through the planted link "sub".
    victim = tmp_path / "victim" / "mytool-integration-9"
    (victim / "x").mkdir(parents=True)
    for p in (victim / "x", victim):
        age(p, now)
    (root / "sub").symlink_to(tmp_path / "victim")
    _, lines = sweep(tmp_path, Host(tmp_path), now=now, globs=("sub/mytool-integration-*",))
    assert victim.exists()
    assert any("refused glob 'sub/mytool-integration-*'" in l for l in lines)


def test_matches_keeps_only_direct_children_of_the_temp_root(tmp_path):
    root = tmp_path / "T"
    (root / "mytool-integration-1").mkdir(parents=True)
    (tmp_path / "victim" / "mytool-integration-2").mkdir(parents=True)
    (root / "sub").symlink_to(tmp_path / "victim")
    assert tc.matches(root, ["mytool-integration-*", "sub/mytool-integration-*", "*/*"]) == [
        root / "mytool-integration-1"]


@pytest.mark.parametrize("glob", ["sub/x-*", "*/x-*", "..", "."])
def test_config_refuses_a_glob_that_leaves_the_temp_root(tmp_path, glob):
    (tmp_path / "shantytown.toml").write_text(f'[ephemeral]\ntool_cache_temp_globs = ["{glob}"]\n')
    with pytest.raises(config.ConfigError):
        config.load(tmp_path)


class Clock:
    """Each tool call advances time by `step` seconds; records the timeouts it was given."""

    def __init__(self, host, step):
        self.host, self.step, self.t, self.timeouts = host, step, 0.0, []

    def __call__(self):
        return self.t

    def run(self, cmd, **kw):
        if Path(cmd[0]).name != "pgrep":
            self.timeouts.append(kw.get("timeout"))
            self.t += self.step
        return self.host(cmd, **kw)


def test_one_pass_spends_at_most_its_budget_and_logs_the_cut(tmp_path, tools):
    import time
    now = time.time()
    _, old, *_ = temp_tree(tmp_path, now)
    host = Host(tmp_path)
    clock = Clock(host, step=tc.PASS_BUDGET_S / 3)
    lines = []
    tc.sweep(tmp_path / "st", policy(tmp_path), run=clock.run, usage=usage(30), log=lines.append,
             now=now, user="u", tmp=tmp_path / "T", clock=clock)
    # go: env, du and clean spend the whole budget; uv and the temp steps are cut.
    assert host.ran("clean", "-cache") and not host.ran("cache", "prune")
    assert old.exists()
    assert sum("pass cut short" in l for l in lines) == 1
    assert all(t is not None and t <= tc.PASS_BUDGET_S for t in clock.timeouts)
    # Each call gets only what is left: clean -cache had a third of the budget.
    assert clock.timeouts[2] == pytest.approx(tc.PASS_BUDGET_S / 3)


def test_a_pass_within_its_budget_is_not_cut(tmp_path, tools):
    host = Host(tmp_path)
    clock = Clock(host, step=1)
    lines = []
    tc.sweep(tmp_path / "st", policy(tmp_path), run=clock.run, usage=usage(30), log=lines.append,
             now=1_000_000.0, user="u", tmp=tmp_path / "T", clock=clock)
    assert host.ran("cache", "prune")
    assert not any("cut short" in l for l in lines)


def test_admission_oldest_first_stops_at_target(tmp_path, tools, monkeypatch):
    free = [27]
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda path: usage(free[0])(path))
    policy = config.Ephemeral(cache_before_spawn=True, disk_floor_gb=25, disk_path=str(tmp_path))
    for name, stamp in [("uv", 20), ("go", 10), ("pip", 30)]:
        folder = tmp_path / name
        folder.mkdir()
        os.utime(folder, (stamp, stamp))
    (tmp_path / "npm").symlink_to(tmp_path / "go")
    actions = []

    def run(cmd, timeout, **kwargs):
        assert 0 < timeout <= 60
        binary = Path(cmd[0]).name
        if binary == "pgrep":
            return subprocess.CompletedProcess(cmd, 0 if "brew" in cmd[-1] else 1)
        if binary == "du":
            return subprocess.CompletedProcess(cmd, 0, "12" if Path(cmd[-1]).name in actions else "50")
        if cmd[1:] in (["cache", "dir"], ["env", "GOCACHE"], ["config", "get", "cache"]):
            return subprocess.CompletedProcess(cmd, 0, str(tmp_path / binary))
        actions.append(binary)
        free[0] += 1.5
        return subprocess.CompletedProcess(cmd, 0, "freed 999 bytes")

    def attempt(now):
        return tc.before_spawn(tmp_path, policy, tc.disk.read(policy, tmp_path), run=run, now=now)

    lines = attempt(1000)
    assert actions == ["go", "uv"]
    assert sum("before=51200 after=12288 freed=38912 bytes" in line for line in lines) == 2
    assert any("brew: skipped" in line for line in lines)
    assert any("npm: skipped" in line for line in lines)
    free[0] = 27
    assert not attempt(1000 + 21599)
    assert attempt(1000 + 21600)
    assert actions == ["go", "uv"] * 2


def test_low_notice_once_with_five_largest(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    policy = config.Ephemeral(cache_before_spawn=True, disk_floor_gb=25, disk_path=str(tmp_path))
    notices = []

    def run(cmd, **kwargs):
        assert cmd[0] == "du"
        return subprocess.CompletedProcess(cmd, 0, "".join(
            f"{i}\t{tmp_path}/dir{i}\n" for i in range(7)) + f"100\t{tmp_path}\n")

    for now, free in [(1, 25), (2, 22), (3, 22), (86401, 23)]:
        reading = tc.disk.read(policy, tmp_path, usage=usage(free))
        tc.low_notice(tmp_path, policy, reading, notices.append, run=run, now=now)
    assert len(notices) == 1
    assert all(f"dir{i}" in notices[0] for i in range(2, 7))
    assert "dir1" not in notices[0] and "dir0" not in notices[0]
    tc.low_notice(tmp_path, policy, reading, notices.append, run=run, now=86402)
    assert len(notices) == 2


@pytest.mark.parametrize("dry_run", [False, True])
def test_disabled_admission_keeps_low_reap_without_reread(tmp_path, monkeypatch, dry_run):
    from shantytown import cli
    policy = config.Ephemeral(disk_floor_gb=25, disk_path=str(tmp_path))
    reading = tc.disk.read(policy, tmp_path, usage=usage(22))
    monkeypatch.setattr(tc.disk, "read", lambda *a: pytest.fail("extra disk reading"))
    monkeypatch.setattr(cli, "_pressure_reap", lambda *a: ["reaped"])
    args = SimpleNamespace(root=tmp_path, dry_run=dry_run)
    assert cli._spawn_floor_reap(args, policy, reading) == ["reaped"]


def test_admission_budget_includes_sizes_and_notice(tmp_path, monkeypatch):
    from shantytown import cli
    host = Host(tmp_path)
    clock = Clock(host, step=0)
    monkeypatch.setattr(tc.time, "monotonic", clock)
    monkeypatch.setattr(tc.shutil, "which", lambda name: name if name in ("go", "uv") else None)
    monkeypatch.setattr(tc.shutil, "disk_usage", usage(22))
    monkeypatch.setattr(cli, "_pressure_reap", lambda *a: ["reaped"])
    timeouts = []

    def run(cmd, timeout, **kwargs):
        assert clock.t < 180
        timeouts.append(timeout)
        clock.t += min(timeout, 25)
        return host(cmd)

    monkeypatch.setattr(tc, "_run", run)
    policy = config.Ephemeral(cache_before_spawn=True, disk_floor_gb=25, disk_path=str(tmp_path))
    lines = cli._spawn_floor_reap(SimpleNamespace(root=tmp_path), policy)
    assert timeouts == [30, 60, 30, 60, 30, 30, 30, 5]
    assert host.calls[-1][0] == "du" and clock.t == 180
    assert any("180 s budget spent" in line for line in lines)
    assert lines[-1] == "reaped"


def test_failed_cleanup_notifies_admin_once(tmp_path, monkeypatch):
    from shantytown import cli
    import json
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew" / "admin.json").write_text(json.dumps(
        {"role": "administrator", "pane": "st-admin", "dangerous": True}))
    monkeypatch.setattr(tc.shutil, "disk_usage", usage(22))
    monkeypatch.setattr(tc.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli, "_pressure_reap", lambda *args: [])
    notices = []
    inbox = SimpleNamespace(deliver=lambda to, body, frm: notices.append((to, body)))
    monkeypatch.setattr(cli, "_inbox", lambda *a, **kw: inbox)

    def run(cmd, **kwargs):
        if cmd[0] == "pgrep":
            return subprocess.CompletedProcess(cmd, 2)
        assert cmd[0] == "du"
        return subprocess.CompletedProcess(cmd, 0, "".join(
            f"{i}\t{cmd[-1]}/folder{i}\n" for i in range(6)))

    monkeypatch.setattr(tc, "_run", run)
    policy = config.Ephemeral(cache_before_spawn=True, disk_floor_gb=25, disk_path=str(tmp_path))
    args = SimpleNamespace(root=tmp_path, dry_run=True)
    assert not cli._spawn_floor_reap(args, policy)
    assert not notices
    args.dry_run = False
    assert cli._spawn_floor_reap(args, policy)
    assert not cli._spawn_floor_reap(args, policy)
    assert len(notices) == 1 and notices[0][0] == "admin"
    assert "folder5" in notices[0][1] and "folder0" not in notices[0][1]


@pytest.mark.parametrize("stage", ["clean", "report"])
@pytest.mark.parametrize("elapsed, expected", [(0.75, [0.25]), (2, [])])
def test_admission_deadline_after_safe(tmp_path, monkeypatch, stage, elapsed, expected):
    clock = Clock(None, step=0)
    scans = []

    def safe(path):
        clock.t += elapsed
        return True

    def run(cmd, timeout, **kwargs):
        assert cmd[0] == "du"
        scans.append(timeout)
        raise subprocess.TimeoutExpired(cmd, timeout)

    p = tc.Pass(tmp_path, run=run, usage=usage(22), log=lambda line: None,
                now=0, clock=clock, deadline=1)
    monkeypatch.setattr(p, "safe", safe)
    if stage == "clean":
        p.clean(tc.Cache("uv", tmp_path, "uv", ["uv"]), admission=True)
    else:
        p.report("uv", tmp_path, 100, "done")
    assert scans == expected


@pytest.mark.parametrize("claim_time, scan_time, expected", [
    (2, 0, []), (0.75, 0.25, [0.25]), (0, 1, [1]),
])
def test_notice_deadline_after_claim_and_scan(tmp_path, monkeypatch, claim_time, scan_time, expected):
    clock = Clock(None, step=0)
    monkeypatch.setattr(tc.time, "monotonic", clock)
    policy = config.Ephemeral(cache_before_spawn=True, disk_floor_gb=25, disk_path=str(tmp_path))
    reading = tc.disk.read(policy, tmp_path, usage=usage(22))
    scans, notices = [], []

    def claim(*args):
        clock.t += claim_time
        return True

    def run(cmd, timeout, **kwargs):
        scans.append(timeout)
        clock.t += scan_time
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(tc, "_claim", claim)
    tc.low_notice(tmp_path, policy, reading, notices.append, run=run, deadline=1)
    assert scans == expected
    assert not notices
