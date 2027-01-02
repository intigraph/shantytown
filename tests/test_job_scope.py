"""A finished job's left-over processes are stopped, in that job's scope only.

The first group runs real processes in real transient scopes of the user's
systemd manager, and is skipped where there is none. One CI job sets
JOB_SCOPE_TESTS_REQUIRED, which turns that skip into a failure, so that these
tests cannot all be skipped everywhere without anybody seeing it. The second group
needs no systemd and covers what must never select a target.
"""
import errno
import functools
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, job_scope, panemem
from test_ephemeral import _rec

RUNTIME = Path(f"/run/user/{os.getuid()}") if hasattr(os, "getuid") else Path("/nonexistent")
SOURCE = str(Path(__file__).resolve().parents[1])
REQUIRED = os.environ.get("JOB_SCOPE_TESTS_REQUIRED") == "1"

# What an agent's pane looks like from outside: commands in sessions of their
# own, one of which ignores TERM. On request it also starts the teardown, as a
# reporting job does, so that the teardown runs inside the scope it clears.
PANE = r"""
import subprocess, sys, time
from pathlib import Path
base, source = Path(sys.argv[1]), sys.argv[2]
CHILD = '''
import signal, sys, time
from pathlib import Path
if sys.argv[1] == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[2]).touch()
time.sleep(300)
'''
for kind in ("polite", "stubborn"):
    child = subprocess.Popen([sys.executable, "-c", CHILD, kind, str(base / (kind + ".up"))],
                             start_new_session=True)
    (base / (kind + ".pid")).write_text(str(child.pid))
while not all((base / (k + ".up")).exists() for k in ("polite", "stubborn")):
    time.sleep(0.02)
(base / "ready").touch()
while not (base / "report").exists():
    time.sleep(0.02)
root, name, pane = (base / "report").read_text().split("\n")
subprocess.Popen([sys.executable, "-c", '''
import os, signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from shantytown import ephemeral as eph
eph.teardown(sys.argv[2], sys.argv[3],
             kill_session=lambda s: os.killpg(int(sys.argv[4]), signal.SIGKILL))
Path(sys.argv[5]).touch()
''', source, root, name, pane, str(base / "torn-down")], cwd="/", start_new_session=True)
time.sleep(300)
"""

# A pane whose agent reports. The report is cli's own ending with a comment that
# blocks until the test releases it. "group" reports from the pane's own process
# group, "session" from a session of its own, as an agent's tool shell does.
REPORTING_PANE = r"""
import os, subprocess, sys, time
from pathlib import Path
base, source, root, name, where = Path(sys.argv[1]), *sys.argv[2:]
left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                        start_new_session=True)
(base / "left.pid").write_text(str(left.pid))
subprocess.Popen([sys.executable, "-c", '''
import os, subprocess, sys, time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
base, root, name, pane = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5]
from shantytown import cli, ephemeral as eph
failure = sys.argv[6]
def denied(*args):
    raise PermissionError("injected")
if failure == "marker":
    create = eph._create_lock
    def fail_once(filename, directory):
        if filename == eph._reporter_file(name):
            eph._create_lock = create
            denied()
        return create(filename, directory)
    eph._create_lock = fail_once
if failure == "setpgid":
    os.setpgid = denied
def comment(item, body):
    if failure in ("marker", "lookup", "setpgid"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                 start_new_session=failure == "marker")
        (base / "child.pid").write_text(str(child.pid))
    (base / "reporter.pid").write_text(str(os.getpid()))
    (base / "blocked").touch()
    while not (base / "release").exists():
        time.sleep(0.02)
    with open(base / "comments", "a") as out:
        out.write(item + "\\n")
cli._panes = lambda a: SimpleNamespace(pane_pid=denied if failure == "lookup" else lambda s: pane)
cli._spawn_result_route = lambda a, panes: (None, None, None)
cli._spawn_item_assignee = lambda a, rec: None
cli._spawn_item_comment = lambda a, actor=None: comment
cli._spawn_result_evidence = lambda a: None
cli._spawn_item_status = lambda a, n, timeout=None: ""
def release(a, rec):
    with open(base / "released", "a") as out:
        out.write("x")
cli._spawn_release_assignee = release
eph.detached_teardown = lambda root, name: None
end = getattr(cli, "_spawn_report_end", None)
a = SimpleNamespace(root=root)
if end:
    end(a, name, "done", "what was done")
else:
    cli._spawn_end(a, name, "done", "what was done", "report", detached=True)
''', source, str(base), root, name, str(os.getpid()), where], start_new_session=where in ("session", "marker"))
time.sleep(300)
"""


def _user_env():
    return {**os.environ, "XDG_RUNTIME_DIR": str(RUNTIME),
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME}/bus"}


def _in_scope(*argv):
    unit = f"tmux-spawn-{uuid.uuid4()}.scope"
    return unit, ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                  f"--unit={unit}", *argv]


@functools.cache
def _no_scopes() -> str:
    if not (RUNTIME / "bus").is_socket():
        return "no systemd user manager"
    try:
        probe = subprocess.run(_in_scope("true")[1], env=_user_env(), capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as error:
        return f"no transient scope: {type(error).__name__}"
    return "" if probe.returncode == 0 else "the user manager refuses a transient scope"


def _cannot_run(why, required=REQUIRED):
    (pytest.fail if required else pytest.skip)(why)


def _until(check, seconds=15.0):
    deadline = time.monotonic() + seconds
    while not (got := check()) and time.monotonic() < deadline:
        time.sleep(0.02)
    return got


def _alive(pid) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except OSError:
        return False


class Pane:
    def __init__(self, base, *args, program=PANE, ready="ready", children=("polite", "stubborn")):
        self.base = base
        base.mkdir()
        self.unit, argv = _in_scope(sys.executable, "-c", program, str(base), SOURCE, *args)
        self.process = subprocess.Popen(argv, env=_user_env(), start_new_session=True)
        self.pid = self.process.pid
        try:
            assert _until((base / ready).exists, 60), "the pane did not start"
        except AssertionError:
            self.kill()
            raise
        self.children = [int((base / f"{k}.pid").read_text()) for k in children]

    def kill(self, _session=None):
        """What killing the tmux session does: the pane's process group."""
        os.killpg(self.pid, signal.SIGKILL)
        self.process.wait(timeout=10)

    def alive(self):
        return [_alive(pid) for pid in self.children]


@pytest.fixture
def pane(tmp_path):
    if why := _no_scopes():
        _cannot_run(why)
    panes = []

    def start(name, *args, **kw):
        panes.append(Pane(tmp_path / name, *args, **kw))
        return panes[-1]
    yield start
    for one in panes:
        subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", one.unit],
                       env=_user_env(), capture_output=True, timeout=10)
        one.process.wait(timeout=10)


def _ended(root, pane, name="eph-review-abcdef", **over):
    rec = _rec(root, name=name)
    rec.update({"state": eph.ENDING, "result": {"verdict": "done", "summary": "s", "at": 1.0},
                "process_scope": job_scope.observe(pane.pid)}, **over)
    eph.write(root, rec)
    return rec


def test_an_ended_jobs_left_over_children_are_stopped_and_no_other_scope_is_touched(tmp_path, pane):
    job, other = pane("job"), pane("other")
    rec = _ended(tmp_path, job)
    assert rec["process_scope"]["scope"] == job.unit
    done = eph.teardown(tmp_path, rec["name"], kill_session=job.kill)
    assert done["state"] == eph.DONE
    assert job.alive() == [False, False]
    # Same program and arguments, another job's scope.
    assert other.alive() == [True, True] and other.process.poll() is None
    (receipt,) = eph.read(tmp_path, rec["name"])["scope_stops"]
    assert (receipt["result"], receipt["scope"], receipt["count"]) == ("stopped", job.unit, 2)
    assert {p["pid"]: p["signal"] for p in receipt["processes"]} == dict(
        zip(job.children, ("SIGTERM", "SIGKILL")))


@pytest.mark.parametrize("over", [
    {"result": None}, {"result": {}}, {"state": "unheard-of"}, {"state": eph.LIVE}])
def test_a_job_whose_end_is_not_proven_is_not_touched(tmp_path, pane, over):
    job = pane("job")
    receipt = job_scope.stop_left_over(_ended(tmp_path, job, **over))
    assert receipt["result"] == "not touched" and "not proven" in receipt["reason"]
    assert job.alive() == [True, True] and job.process.poll() is None


def test_an_attended_apply_that_has_not_finished_is_not_cut_off(tmp_path, pane):
    job = pane("job")
    rec = _ended(tmp_path, job)
    rec["apply_run"] = {"state": "running", "pid": job.children[0]}
    receipt = job_scope.stop_left_over(rec)
    assert receipt["result"] == "not touched" and "apply" in receipt["reason"]
    assert job.alive() == [True, True]
    job.kill()
    rec["apply_run"]["state"] = "stopped"
    assert job_scope.stop_left_over(rec)["result"] == "stopped"
    assert job.alive() == [False, False]


def test_a_teardown_without_a_stored_result_leaves_the_scope_alone(tmp_path, pane):
    job = pane("job")
    rec = _ended(tmp_path, job, result=None)
    done = eph.teardown(tmp_path, rec["name"], kill_session=job.kill)
    assert job.alive() == [True, True]
    assert done["scope_stops"][0]["result"] == "not touched"


def test_a_teardown_running_inside_the_jobs_own_scope_survives_it(tmp_path, pane):
    job = pane("job")
    rec = _ended(tmp_path, job)
    (job.base / "report.tmp").write_text(f"{tmp_path}\n{rec['name']}\n{job.pid}")
    (job.base / "report.tmp").rename(job.base / "report")
    assert _until((job.base / "torn-down").exists, 30), "the teardown was killed by its own sweep"
    assert job.alive() == [False, False]
    after = eph.read(tmp_path, rec["name"])
    assert after["state"] == eph.DONE and after["scope_stops"][0]["result"] == "stopped"


def test_a_finished_jobs_scope_is_not_swept_a_second_time(tmp_path, pane):
    """The pass that finished the job drains the queue from inside that scope."""
    job = pane("job")
    rec = _ended(tmp_path, job, state=eph.DONE)
    eph.teardown(tmp_path, rec["name"], kill_session=lambda _s: None)
    assert job.alive() == [True, True]
    assert "scope_stops" not in eph.read(tmp_path, rec["name"])


def test_a_scope_that_is_gone_has_nothing_left(tmp_path, pane):
    job = pane("job")
    rec = _ended(tmp_path, job)
    subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", job.unit],
                   env=_user_env(), check=True, timeout=10)
    job.process.wait(timeout=10)
    assert _until(lambda: job.alive() == [False, False])
    assert job_scope.stop_left_over(rec)["result"] == "nothing left"


def _reporting(tmp_path, pane, where, monkeypatch):
    """A live job whose report has stored its result and is blocked in its comment."""
    monkeypatch.setattr(eph, "REPORT_WAIT_S", 60, raising=False)
    rec = _rec(tmp_path, name="eph-task-abcdef", state=eph.LIVE)
    job = pane("job", str(tmp_path), rec["name"], where, program=REPORTING_PANE,
               ready="blocked", children=("left",))
    with eph.lock(tmp_path):
        current = eph.read(tmp_path, rec["name"])
        assert current["state"] == eph.ENDING and current["result"]["verdict"] == "done"
        current["process_scope"] = job_scope.observe(job.pid)
        assert current["process_scope"]["scope"] == job.unit
        eph.write(tmp_path, current)
    return rec["name"], job, int((job.base / "reporter.pid").read_text())


@pytest.mark.parametrize("where", ["group", "session"])
def test_a_teardown_from_outside_lets_the_report_finish_first(tmp_path, pane, monkeypatch, where):
    name, job, pid = _reporting(tmp_path, pane, where, monkeypatch)
    done = []
    outside = threading.Thread(target=lambda: done.append(
        eph.teardown(tmp_path, name, kill_session=job.kill)))
    outside.start()
    # Longer than the settle time after which the sweep used to signal.
    outside.join(job_scope.SETTLE_S + 1.5)
    assert outside.is_alive() and _alive(pid) and job.process.poll() is None
    (job.base / "release").touch()
    outside.join(60)
    assert done and done[0]["state"] == eph.DONE
    assert (job.base / "comments").read_text().splitlines() == ["it-1"]
    assert (job.base / "released").read_text() == "x", "the item was not freed"
    assert len(list((tmp_path / "events").rglob("*.json"))) == 1
    assert job.alive() == [False]
    (receipt,) = done[0]["scope_stops"]
    assert receipt["result"] == "stopped" and "reporter" not in receipt, receipt
    assert job.children[0] in [p["pid"] for p in receipt["processes"]]
    assert not list(eph.ledger_dir(tmp_path).glob(".reporter-*"))


@pytest.mark.parametrize("where", ["group", "session"])
def test_a_report_that_hangs_does_not_keep_the_left_overs(tmp_path, pane, monkeypatch, where):
    name, job, pid = _reporting(tmp_path, pane, where, monkeypatch)
    monkeypatch.setattr(eph, "REPORT_WAIT_S", 1, raising=False)
    done = eph.teardown(tmp_path, name, kill_session=job.kill)
    assert done["state"] == eph.DONE and job.alive() == [False]
    assert _alive(pid), "the report was stopped"
    (receipt,) = done["scope_stops"]
    assert receipt["result"] == "stopped" and receipt["reporter"]["pid"] == pid
    assert pid not in [p["pid"] for p in receipt["processes"]]
    # It is only late: what it still had to say arrives, once.
    (job.base / "release").touch()
    assert _until(lambda: not _alive(pid), 60)
    assert (job.base / "comments").read_text().splitlines() == ["it-1"]


# --- no systemd needed ---------------------------------------------------------

def test_a_required_run_fails_where_it_would_be_skipped():
    with pytest.raises(pytest.fail.Exception):
        _cannot_run("no systemd user manager", required=True)
    with pytest.raises(pytest.skip.Exception):
        _cannot_run("no systemd user manager", required=False)


def test_one_ci_job_runs_the_real_scopes_and_cannot_skip_them():
    import yaml
    jobs = yaml.safe_load((Path(SOURCE) / ".github/workflows/ci.yml").read_text())["jobs"]
    steps = [step for job in jobs.values() for step in job.get("steps", [])
             if (step.get("env") or {}).get("JOB_SCOPE_TESTS_REQUIRED") == "1"]
    assert len(steps) == 1 and "tests/test_job_scope.py" in steps[0]["run"]


HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from shantytown import ephemeral as eph
with eph.reporting(Path(sys.argv[2]), sys.argv[3]):
    print("held", flush=True)
    time.sleep(300)
"""


@pytest.fixture
def held(tmp_path):
    """A job that is ending while another process still reports it."""
    rec = _rec(tmp_path)
    rec.update(state=eph.ENDING, ended_at=time.time(),
               result={"verdict": "done", "summary": "s", "at": 1.0})
    eph.write(tmp_path, rec)
    process = subprocess.Popen([sys.executable, "-c", HOLDER, SOURCE, str(tmp_path), rec["name"]],
                               stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == "held\n"
    yield rec, process
    process.kill()
    process.wait()
    process.stdout.close()


def test_the_reaper_comes_back_later_while_a_job_still_reports(tmp_path, held):
    rec, process = held
    ended = []

    def reap():
        return "\n".join(eph.reap(tmp_path, pane_alive=lambda p: True, now=time.time(),
                                  end=lambda *a: ended.append(a)))
    assert "still reporting" in reap() and ended == []
    # Killed, not finished: the kernel frees the lock, whatever the file says.
    process.kill()
    process.wait()
    assert "finishing interrupted teardown" in reap() and ended == [(rec["name"], None, None)]


def test_the_wait_for_a_report_counts_from_the_result_and_is_bounded(tmp_path, held):
    rec, _process = held
    assert 0 < eph.report_wait(tmp_path, rec) <= eph.REPORT_WAIT_S
    assert eph.report_wait(tmp_path, dict(rec, ended_at=time.time() + 9e6)) <= eph.REPORT_WAIT_S
    assert eph.report_wait(tmp_path, dict(rec, ended_at=time.time() - eph.REPORT_WAIT_S)) == 0


def test_a_report_is_known_by_its_start_time_and_never_by_the_pid_alone(tmp_path, held, monkeypatch):
    rec, process = held
    if not job_scope.started(process.pid):
        pytest.skip("no /proc")
    assert eph.reporter(tmp_path, rec["name"]) == {"pid": process.pid}
    monkeypatch.setattr(job_scope, "started", lambda pid: "1")
    assert eph.reporter(tmp_path, rec["name"]) == {"pid": None}
    # It runs, but which process it is cannot be said: nothing may be signalled.
    fake = _fake_scope(monkeypatch, [process.pid])
    monkeypatch.setattr(job_scope, "_signal", lambda *a: pytest.fail("signalled"))
    receipt = job_scope.stop_left_over(fake, reporter=lambda: eph.reporter(tmp_path, rec["name"]))
    assert receipt["result"] == "unknown" and "identified" in receipt["reason"]


def test_a_second_report_cannot_run_unmarked(tmp_path, held):
    rec, process = held
    with pytest.raises(eph.Refused, match="cannot mark report"):
        with eph.reporting(tmp_path, rec["name"]):
            pytest.fail("second report ran unmarked")
    assert eph.reporter(tmp_path, rec["name"]) is not None, "the first report lost its mark"


def _path(scope, uid=None):
    uid = os.getuid() if uid is None else uid
    return f"/user.slice/user-{uid}.slice/user@{uid}.service/{scope}"


GOOD = "tmux-spawn-0f0e.scope"


@pytest.mark.parametrize("entry", [
    None, {}, "text", {"scope": None, "reason": "pane never settled"},
    {"scope": "session-7.scope", "cgroup": _path("session-7.scope")},
    {"scope": GOOD, "cgroup": _path("tmux-spawn-other.scope")},
    {"scope": GOOD, "cgroup": _path(GOOD, uid=os.getuid() + 1)},
    {"scope": GOOD, "cgroup": _path("x/../" + GOOD)},
    {"scope": GOOD, "cgroup": None}, {"scope": GOOD}])
def test_only_a_recorded_private_scope_is_ever_read_or_signalled(monkeypatch, entry):
    monkeypatch.setattr(panemem, "scope_pids", lambda path: pytest.fail("read " + path))
    receipt = job_scope.stop_left_over(
        {"state": eph.ENDING, "result": {"verdict": "done"}, "process_scope": entry})
    assert receipt["result"] == "not touched" and receipt["reason"]


def _fake_scope(monkeypatch, pids, *, fake_pin=True):
    if fake_pin:
        monkeypatch.setattr(job_scope, "_pin", lambda pid: nullcontext(-1))
    monkeypatch.setattr(job_scope, "_left", lambda path: list(pids))
    monkeypatch.setattr(job_scope, "_protected", lambda *args: False)
    for name in ("SETTLE_S", "TERM_WAIT_S", "KILL_WAIT_S"):
        monkeypatch.setattr(job_scope, name, 0.1)
    return {"state": eph.ENDING, "result": {"verdict": "done"},
            "process_scope": {"scope": GOOD, "cgroup": _path(GOOD)}}


def test_a_process_that_survives_is_reported_and_not_called_stopped(monkeypatch):
    rec = _fake_scope(monkeypatch, [4242])
    monkeypatch.setattr(job_scope, "started", lambda pid: "1")
    monkeypatch.setattr(job_scope, "_describe", lambda pid: "sleep")
    monkeypatch.setattr(job_scope, "_signal", lambda *args: False)
    receipt = job_scope.stop_left_over(rec)
    assert receipt["left_count"] == 1
    assert (receipt["result"], receipt["left"], receipt["count"]) == ("still running", [4242], 0)


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="pidfd is Linux only")
def test_a_pid_that_is_no_longer_in_the_scope_is_not_signalled(monkeypatch):
    rec = _fake_scope(monkeypatch, [])
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        monkeypatch.setattr(job_scope, "_left", lambda path: [bystander.pid])
        assert job_scope.stop_left_over(rec)["result"] == "still running"
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


def test_an_unreadable_scope_is_unknown_and_does_not_stop_the_teardown(tmp_path, monkeypatch):
    def denied(path):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(job_scope, "_left", denied)
    rec = _rec(tmp_path)
    rec.update(state=eph.ENDING, result={"verdict": "done", "summary": "s", "at": 1.0},
               process_scope={"scope": GOOD, "cgroup": _path(GOOD)})
    eph.write(tmp_path, rec)
    done = eph.teardown(tmp_path, rec["name"], kill_session=lambda _s: None)
    assert done["state"] == eph.DONE
    assert done["scope_stops"][0]["result"] == "unknown"


def test_the_launch_records_the_scope_of_a_job_and_of_nothing_else(tmp_path, monkeypatch):
    rec = _rec(tmp_path)
    asked = []
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(job_scope, "observe", lambda pid: asked.append(pid) or {"scope": GOOD})
    a, panes = SimpleNamespace(root=tmp_path), SimpleNamespace(pane_pid=lambda s: "7")
    cli._record_job_scope(a, SimpleNamespace(name="ian"), panes, "st-ian")
    assert asked == []
    cli._record_job_scope(a, SimpleNamespace(name=rec["name"]), panes, "s")
    assert asked == ["7"] and eph.read(tmp_path, rec["name"])["process_scope"] == {"scope": GOOD}
    # A pane that cannot be read is recorded as such and never raises.
    cli._record_job_scope(a, SimpleNamespace(name=rec["name"]), SimpleNamespace(), "s")
    assert eph.read(tmp_path, rec["name"])["process_scope"]["scope"] is None


@pytest.mark.skipif(not Path("/proc/self/exe").exists(), reason="requires procfs")
def test_only_executable_basename_reaches_the_ledger(tmp_path, monkeypatch):
    secret = "abc/DEF+123"
    script = tmp_path / secret
    script.parent.mkdir()
    script.write_text("import time; time.sleep(60)")
    child = subprocess.Popen([sys.executable, secret], cwd=tmp_path,
                             env=dict(os.environ, TEST_MARKER="environment-marker"))
    try:
        pids = [child.pid]
        rec = _rec(tmp_path)
        rec.update(_fake_scope(monkeypatch, pids))
        eph.write(tmp_path, rec)
        monkeypatch.setattr(job_scope, "_signal", lambda pid, *a: pids.pop() == pid)
        eph._stop_left_over(tmp_path, rec["name"], rec)
        for file in eph.ledger_dir(tmp_path).rglob("*.json"):
            assert secret not in file.read_text()
            assert "environment-marker" not in file.read_text()
        receipt, = eph.read(tmp_path, rec["name"])["scope_stops"]
        process, = receipt["processes"]
        assert process["command"] == Path(sys.executable).resolve().name
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="requires procfs")
@pytest.mark.parametrize("failure", ["marker", "lookup", "setpgid"])
def test_blocked_report_survives_setup_failure(tmp_path, monkeypatch, failure):
    rec = _rec(tmp_path, name="eph-task-abcdef", state=eph.LIVE)
    name = rec["name"]
    # A private session exercises group separation even without a user manager.
    process = subprocess.Popen([sys.executable, "-c", REPORTING_PANE, str(tmp_path),
                                SOURCE, str(tmp_path), name, failure], start_new_session=True)
    def pid(kind):
        return int((tmp_path / f"{kind}.pid").read_text())
    try:
        assert _until((tmp_path / "blocked").exists)
        reporter, child = pid("reporter"), pid("child")
        current = eph.read(tmp_path, name)
        result = current["result"]
        assert result["verdict"] == "done"
        current["process_scope"] = _fake_scope(monkeypatch, [reporter, child])["process_scope"]
        if failure != "marker":
            current["ended_at"] = time.time() - 180
            assert eph.report_wait(tmp_path, current) == 0
            assert os.getpgid(reporter) == os.getpgid(child) == process.pid
        eph.write(tmp_path, current)
        signals = []
        monkeypatch.setattr(job_scope, "_signal", lambda pid, *args: signals.append(pid))
        if failure == "marker":
            assert os.getsid(child) == child
            assert eph.report_wait(tmp_path, current) > 0
        else:
            with pytest.raises(eph.Refused, match="separation unproven"):
                eph.teardown(tmp_path, name, kill_session=lambda s: signals.append(s))
            eph.reap(tmp_path, pane_alive=lambda p: True, now=time.time(),
                     end=lambda *a: pytest.fail("premature teardown"))
            assert not signals
            assert eph.read(tmp_path, name)["state"] == eph.ENDING
        assert _alive(reporter) and _alive(child)
        (tmp_path / "release").touch()
        assert _until(lambda: not _alive(reporter))
        assert (tmp_path / "comments").read_text().splitlines() == ["it-1"]
        monkeypatch.setattr(job_scope, "_left", lambda path: [])
        done = eph.teardown(tmp_path, name, kill_session=lambda s: signals.append(s))
        assert done["state"] == eph.DONE and done["result"] == result
        assert signals == [f"st-{name}"]
    finally:
        for kind in ("child", "reporter", "left"):
            if (tmp_path / f"{kind}.pid").exists() and _alive(pid(kind)):
                os.kill(pid(kind), signal.SIGKILL)
        process.kill()
        process.wait()


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENODEV])
def test_churn_cannot_stall_teardown(tmp_path, monkeypatch, code):
    calls = []
    def churn(path):
        calls.append(path)
        assert len(calls) <= 4, "unbounded retries"
        raise OSError(code, "child disappeared")
    monkeypatch.setattr(panemem, "scope_pids", churn)
    monkeypatch.setattr(job_scope, "Path", lambda path: SimpleNamespace(stat=lambda: None))
    monkeypatch.setattr(job_scope, "_signal", lambda *a: pytest.fail("signalled"))
    rec = _rec(tmp_path)
    rec.update(state=eph.ENDING, result={"verdict": "done", "summary": "s", "at": 1.0},
               process_scope={"scope": GOOD, "cgroup": _path(GOOD)})
    eph.write(tmp_path, rec)
    done = eph.teardown(tmp_path, rec["name"], kill_session=lambda s: None)
    assert done["state"] == eph.DONE and calls
    assert done["scope_stops"][0]["result"] == "unknown"


@pytest.mark.parametrize("code, expected", [
    (errno.ENOENT, "nothing left"), (errno.ENODEV, "unknown"), (errno.EACCES, "unknown")])
def test_scope_read_and_stat_both_fail(monkeypatch, code, expected):
    calls = []

    def unreadable(path):
        calls.append(path)
        assert len(calls) <= 3
        raise OSError(errno.ENODEV, "read failed")

    class ScopePath(type(Path())):
        def stat(self):
            raise OSError(code, "stat failed")

        def exists(self):
            return False  # Python 3.14 suppresses every stat error.

    monkeypatch.setattr(panemem, "scope_pids", unreadable)
    monkeypatch.setattr(job_scope, "Path", ScopePath)
    monkeypatch.setattr(job_scope, "_signal", lambda *a: pytest.fail("signalled"))
    receipt = job_scope.stop_left_over({
        "state": eph.ENDING, "result": {"verdict": "done"},
        "process_scope": {"scope": GOOD, "cgroup": _path(GOOD)}})
    assert calls and receipt["result"] == expected


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
@pytest.mark.parametrize("exits", [True, False])
def test_missing_stat_is_unknown_unless_the_pinned_target_exited(monkeypatch, exits):
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
        pids = [child.pid]
        rec = _fake_scope(monkeypatch, pids, fake_pin=False)
        monkeypatch.setattr(job_scope, "SETTLE_S", 0)
        monkeypatch.setattr(job_scope, "_describe", lambda pid: "helper")
        sent = []

        def protect(pid, protected):
            if sent:
                if exits:
                    child.communicate(b"done\n", timeout=10)
                    pids.clear()
                raise FileNotFoundError("stat disappeared")
            return False

        monkeypatch.setattr(job_scope, "_protected", protect)
        monkeypatch.setattr(job_scope, "_signal", lambda pid, *args: sent.append(pid) or True)
        try:
            receipt = job_scope.stop_left_over(rec)
        finally:
            if child.poll() is None:
                child.communicate(b"done\n", timeout=10)
        assert sent == [child.pid]
        assert receipt["result"] == ("stopped" if exits else "unknown"), receipt
        assert receipt["unknown_count"] == (0 if exits else 1)


def test_unreadable_process_is_named_and_spared(monkeypatch):
    rec = _fake_scope(monkeypatch, [4242])
    monkeypatch.setattr(job_scope, "started", lambda pid: "")
    monkeypatch.setattr(job_scope, "_signal", lambda *args: pytest.fail("signalled"))
    receipt = job_scope.stop_left_over(rec)
    assert receipt["result"] == "unknown"
    assert receipt["unknown"] == [4242] and receipt["unknown_count"] == 1


def test_transient_unreadable_identity_is_never_retried(monkeypatch):
    rec = _fake_scope(monkeypatch, [4242])
    reads = iter(["1", "", "1"])
    sent = []
    monkeypatch.setattr(job_scope, "started", lambda pid: next(reads, "1"))
    monkeypatch.setattr(job_scope, "_describe", lambda pid: "helper")
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: _path(GOOD))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig: sent.append(sig), raising=False)
    receipt = job_scope.stop_left_over(rec)
    assert sent == []
    assert list(reads) == ["1"]
    assert receipt["result"] == "unknown"
    assert receipt["unknown"] == [4242] and receipt["unknown_count"] == 1


def _missing_marks(shell, *marks, wait_s=10):
    """The marks the pane's environment still lacks when the wait ends.

    tmux returns once it has forked the pane, not once the pane has exec'd. Until
    then /proc shows the server's environment, and during the exec an empty one.
    A single read there failed the order check on a loaded runner.
    """
    deadline = time.monotonic() + wait_s
    while True:
        env = Path(f"/proc/{shell}/environ").read_bytes().split(b"\0")
        missing = [mark for mark in marks if mark not in env]
        if not missing or time.monotonic() >= deadline:
            return missing
        time.sleep(0.01)


@pytest.mark.parametrize("wait_s, reads, missing", [
    (10, [b"HOME=/server\0", b"", b"TMUX_PANE=%0\0TMUX=/a,1,0\0"], []),
    (10, [b"TMUX_PANE=%0\0", b"TMUX_PANE=%0\0TMUX=/a,1,0\0"], []),
    (0, [b""], [b"TMUX_PANE=%0", b"TMUX=/a,1,0"]),
    (0.05, [b"TMUX_PANE=%0\0"], [b"TMUX=/a,1,0"]),
])
def test_pane_marks_are_awaited_and_their_absence_reported(monkeypatch, wait_s, reads, missing):
    left = list(reads)
    # The last read repeats, as it does for a pane that never changes again.
    monkeypatch.setattr(Path, "read_bytes",
                        lambda path: left.pop(0) if len(left) > 1 else left[0])
    assert _missing_marks(4242, b"TMUX_PANE=%0", b"TMUX=/a,1,0", wait_s=wait_s) == missing


@pytest.fixture(params=["fixture", "tmux"])
def pane_servers(request, monkeypatch, tmp_path):
    if request.param == "fixture":
        return [("123", "/tmp/origin"), ("456", "/tmp/other")]
    if not shutil.which("tmux"):
        pytest.skip("requires tmux")
    from shantytown.tmux import Tmux

    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR"):
        monkeypatch.delenv(key, raising=False)
    servers = []
    for _ in range(2):
        socket = f"test-{uuid.uuid4().hex}"
        cmd = ["tmux", "-L", socket]
        subprocess.run([*cmd, "-f", "/dev/null", "new-session", "-d", "-s", "test",
                        "sleep 60"], check=True, timeout=5)
        request.addfinalizer(lambda cmd=cmd: subprocess.run([*cmd, "kill-server"], timeout=5))
        shell, pane, pid, path = Tmux(socket).pane_identity("test")
        assert pane == "%0"
        assert not _missing_marks(shell, b"TMUX_PANE=%0", os.fsencode(f"TMUX={path},{pid},0"))
        servers.append((pid, path))
    assert servers[0][0] != servers[1][0] and servers[0][1] != servers[1][1]
    return servers


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_detached_server_and_grandchild_without_scope(tmp_path, pane_servers):
    (pid, path), (other_pid, other_path) = pane_servers
    rec = _rec(tmp_path, workspace=str(tmp_path / "checkout"), state=eph.ENDING,
               process_scope={"scope": None, "reason": "no private scope", "pane_id": "%0",
                              "socket_path": path, "server_pid": pid},
               result={"verdict": "done", "summary": "saved", "at": 1.0})
    env = dict(os.environ, SHANTY_AGENT=rec["name"], TMPDIR=str(eph.job_tmpdir(rec)),
               TMUX_PANE="%0", TMUX=f"{path},{pid},0")
    program = """
import http.server, subprocess, sys
with http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler) as server:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                             start_new_session=True)
    print(child.pid, flush=True)
    server.serve_forever()
"""
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                             env=dict(env, SHANTY_AGENT=rec["name"] + "2"))
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                               env=dict(env, TMUX_PANE="%99"))
    twin = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                            env=dict(env, TMUX=f"{other_path},{other_pid},0"))
    server = subprocess.Popen([sys.executable, "-c", program], env=env, start_new_session=True,
                              stdout=subprocess.PIPE, text=True)
    child = None
    try:
        child = int(server.stdout.readline())
        assert os.getsid(child) == child and os.getsid(server.pid) == server.pid
        # Teardown runs beside the job, so its own descendant exclusion stays real.
        subprocess.run([sys.executable, "-c", """
import sys
sys.path.insert(0, sys.argv[1])
from shantytown import ephemeral as eph, panemem, job_scope
from pathlib import Path
root, name, parent, *pids = sys.argv[2:]
# Restrict discovery to the fixture and catch any foreign signal before delivery.
class FixturePath(type(Path())):
    def iterdir(self):
        assert self == Path("/proc")
        return (self / pid for pid in pids)

job_scope.Path = FixturePath
panemem._cgroup_path_of_pid = lambda pid: "/user.slice"
send = job_scope._signal
def guarded(pid, *args):
    assert str(pid) in pids[:2], f"foreign signal to {pid}"
    return send(pid, *args)
job_scope._signal = guarded
eph.JOB_TMP_PARENT = Path(parent)
eph._stop_left_over(root, name, eph.read(root, name))
""", SOURCE, str(tmp_path), rec["name"], str(eph.JOB_TMP_PARENT),
            str(server.pid), str(child), str(twin.pid), str(foreign.pid), str(other.pid)],
            check=True, timeout=30)
        after = eph.read(tmp_path, rec["name"])
        assert after["result"] == rec["result"]
        receipt, = after["scope_stops"]
        assert {p["pid"] for p in receipt["processes"]} == {server.pid, child}, receipt
        assert server.wait(timeout=3) == -signal.SIGTERM and not _alive(child)
        assert other.poll() is None and foreign.poll() is None and twin.poll() is None
    finally:
        if child and _alive(child):
            os.kill(child, signal.SIGKILL)
        for proc in (server, other, foreign, twin):
            proc.kill()
            proc.wait()
        server.stdout.close()


def test_kill_requires_ten_seconds_after_term(monkeypatch):
    assert job_scope.TERM_WAIT_S == 10
    rec = _fake_scope(monkeypatch, [4242])
    monkeypatch.setattr(job_scope, "TERM_WAIT_S", 10)
    monkeypatch.setattr(job_scope, "started", lambda pid: "1")
    monkeypatch.setattr(job_scope, "_describe", lambda pid: "sleep")
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    monkeypatch.setattr(job_scope, "time", SimpleNamespace(time=time.time, monotonic=clock.monotonic,
                                                         sleep=clock.sleep))
    sent = []

    def send(pid, path, sig, start, fd, protected):
        sent.append((sig, clock.now))
        return True

    monkeypatch.setattr(job_scope, "_signal", send)
    job_scope.stop_left_over(rec)
    assert [sig for sig, _ in sent] == [signal.SIGTERM, signal.SIGKILL]
    assert sent[1][1] - sent[0][1] >= 10


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_reused_pid_in_same_scope_does_not_inherit_kill(monkeypatch):
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: _path(GOOD))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: pytest.fail("signalled"))
    assert not job_scope._signal(os.getpid(), _path(GOOD), signal.SIGKILL, "old", -1, set())


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_active_report_excluded_from_scope(tmp_path, held, monkeypatch):
    rec, process = held
    rec.update(process_scope={"scope": GOOD, "cgroup": _path(GOOD)})
    monkeypatch.setattr(job_scope, "_left", lambda path: [process.pid])
    # The fixture is also our child. Exercise report protection on its own.
    protected = job_scope._protected
    monkeypatch.setattr(job_scope, "_protected",
                        lambda pid, spared: protected(pid, spared - {os.getpid()}))
    monkeypatch.setattr(job_scope, "_signal", lambda *args: pytest.fail("signalled reporter"))
    eph._stop_left_over(tmp_path, rec["name"], rec)
    after = eph.read(tmp_path, rec["name"])
    assert after["result"] == rec["result"]
    assert after["scope_stops"][0]["reporter"]["pid"] == process.pid
    assert process.poll() is None


@pytest.mark.parametrize("race", ["reuse", "lost_parent", "late_protection"])
def test_protection_is_checked_under_pin(monkeypatch, race):
    protected = job_scope._protected
    rec = _fake_scope(monkeypatch, [4242], fake_pin=False)
    monkeypatch.setattr(job_scope, "SETTLE_S", 0)
    started = []
    pinned = []
    checks = []
    sent = []

    def stat(path):
        if path == "/proc/77/stat":
            raise FileNotFoundError("parent gone")
        assert path == "/proc/4242/stat"
        if race == "lost_parent":
            return b"4242 (helper) S 77"
        # A reporter child replaces the listed process before its first start
        # read, or its protected parent becomes visible at the final check.
        if pinned and (race == "reuse" or started):
            checks.append(path)
            return b"4242 (helper) S 101"
        return b"4242 (helper) S 1"

    monkeypatch.setattr(job_scope, "_protected", protected)
    monkeypatch.setattr(job_scope, "Path", lambda path: SimpleNamespace(read_bytes=lambda: stat(path)))
    monkeypatch.setattr(job_scope, "os", SimpleNamespace(
        getpid=lambda: 100, pidfd_open=lambda pid: pinned.append(pid) or 17,
        close=lambda fd: pinned.pop()))
    # The fake descriptor represents a live target even if its parent vanished.
    monkeypatch.setattr(job_scope, "select", SimpleNamespace(
        POLLIN=1, poll=lambda: SimpleNamespace(register=lambda *args: None, poll=lambda ms: [])))
    monkeypatch.setattr(job_scope, "started", lambda pid: started.append(pid) or "replacement")
    monkeypatch.setattr(job_scope, "_describe", lambda pid: "helper")
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: _path(GOOD))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: sent.append(args),
                        raising=False)
    receipt = job_scope.stop_left_over(rec, reporter=lambda: {"pid": 101})
    assert not sent and not pinned
    if race == "lost_parent":
        assert receipt["result"] == "unknown" and receipt["unknown"] == [4242]
    else:
        assert checks and receipt["count"] == 0


def _stat(state=b"S", flags=0):
    """/proc/PID/stat of a process whose name is as awkward as the kernel allows."""
    return b"4242 (a) R 1 (b) %s 1 1 1 0 -1 %d 0 0" % (state, flags)


STARTING = _stat(b"R", job_scope.FORKED_NO_EXEC)


@pytest.mark.parametrize("foreign", ["scope", "pane", "neither"])
def test_matching_marks_do_not_claim_an_independent_pane(monkeypatch, tmp_path, foreign):
    proc = tmp_path / "4242"
    proc.mkdir()
    marks = job_scope._Marks(b"SHANTY_AGENT=test", b"TMPDIR=/job", "%42", "123", "/tmp/a,b")
    env = [marks.agent, marks.tmpdir, b"TMUX=/tmp/a,b,123,2"]
    env.append(b"TMUX_PANE=%99" if foreign == "pane" else b"TMUX_PANE=%42")
    (proc / "environ").write_bytes(b"\0".join(env))
    (proc / "stat").write_bytes(_stat())
    monkeypatch.setattr(job_scope, "Path", lambda path: proc)
    group = _path(GOOD) if foreign == "scope" else "/user.slice"
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: group)
    assert job_scope._marked(4242, marks) is (foreign == "neither")


def _unscoped(monkeypatch, tmp_path, *pids):
    """An ended job without a scope, on a host that runs only these processes."""
    class Proc(type(Path())):
        def iterdir(self):
            assert self == Path("/proc")
            return (self / str(pid) for pid in pids)

    monkeypatch.setattr(job_scope, "Path", Proc)
    return _rec(tmp_path, workspace=str(tmp_path / "checkout"), state=eph.ENDING,
                process_scope={"scope": None, "pane_id": "%0", "server_pid": "123",
                               "socket_path": "/a"}, result={"verdict": "done"})


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires /proc")
def test_a_live_process_with_an_empty_environment_is_unknown(monkeypatch, tmp_path):
    process = subprocess.Popen(["sleep", "60"], env={})
    try:
        receipt = job_scope.stop_left_over(_unscoped(monkeypatch, tmp_path, process.pid))
        assert receipt["result"] == "unknown", receipt
        assert receipt["unknown"] == [process.pid] and receipt["count"] == 0
        assert process.poll() is None
    finally:
        process.kill()
        process.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires /proc")
@pytest.mark.parametrize("child, expected", [("runs", "unknown"), ("sleeps", "nothing left")])
def test_a_live_fork_that_may_still_start_a_program_is_unknown(
        monkeypatch, tmp_path, child, expected):
    """posix_spawn and vfork return before the child has its own environment. Here the
    child stays in that state, so the kernel's own flags are read and no race is needed."""
    parent = subprocess.Popen([sys.executable, "-c", """
import os, signal, sys
pid = os.fork()
while not pid:
    if sys.argv[1] == "sleeps":
        signal.pause()
print(pid, flush=True)
signal.pause()
""", child], env={"HOME": "/foreign"}, stdout=subprocess.PIPE, text=True)
    pid = None
    try:
        pid = int(parent.stdout.readline())
        state = "S" if child == "sleeps" else "R"
        _until(lambda: Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] == state)
        receipt = job_scope.stop_left_over(_unscoped(monkeypatch, tmp_path, pid))
        assert receipt["result"] == expected, receipt
        assert receipt.get("unknown", []) == ([pid] if child == "runs" else [])
        assert receipt["count"] == 0 and _alive(pid)
    finally:
        if pid:
            os.kill(pid, signal.SIGKILL)
        parent.kill()
        parent.communicate()


def _environs(monkeypatch, tmp_path, read, pids=lambda: [4242], stat=lambda pid: _stat()):
    """`_unscoped`, with made-up processes, a clock that only sleeping moves, and the
    signals that were sent. `read(pid, marks)` is what the environment reads, and
    `stat(pid)` what the kernel says about the process."""
    rec = _unscoped(monkeypatch, tmp_path)
    marks = b"\0".join([b"SHANTY_AGENT=" + rec["name"].encode(),
                        b"TMPDIR=" + os.fsencode(eph.job_tmpdir(rec)),
                        b"TMUX=/a,123,0", b"TMUX_PANE=%0", b""])

    class Proc(type(Path())):
        def iterdir(self):
            return (self / str(pid) for pid in pids())

        def stat(self):
            return SimpleNamespace(st_uid=os.getuid())

        def read_bytes(self):
            if self.name == "stat":
                return stat(int(self.parent.name))
            assert self.name == "environ"
            value = read(int(self.parent.name), marks)
            if isinstance(value, OSError):
                raise value
            return value

    clock = SimpleNamespace(now=0.0, sent=[])
    monkeypatch.setattr(job_scope, "Path", Proc)
    monkeypatch.setattr(job_scope, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds)))
    monkeypatch.setattr(job_scope, "_pin", nullcontext)
    monkeypatch.setattr(job_scope, "_protected", lambda *args: False)
    monkeypatch.setattr(job_scope, "started", lambda pid: "1")
    monkeypatch.setattr(job_scope, "_describe", lambda pid: "helper")
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: "/user.slice")
    monkeypatch.setattr(signal, "pidfd_send_signal",
                        lambda pid, sig: clock.sent.append((pid, sig)), raising=False)
    return rec, clock


@pytest.mark.parametrize("last, expected", [
    ("marks", "stopped"),                  # caught during its exec
    (b"HOME=/\0", "nothing left"),         # exec'd without the marks: not the job's
    (FileNotFoundError("gone"), "nothing left"),
    (b"", "unknown"),
])
def test_an_empty_environment_is_read_again_before_it_counts(monkeypatch, tmp_path, last, expected):
    early = [b"", b""]
    rec, clock = _environs(
        monkeypatch, tmp_path,
        lambda pid, marks: early.pop() if early else marks if last == "marks" else last,
        pids=lambda: [] if clock.sent else [4242])
    receipt = job_scope.stop_left_over(rec)
    assert not early and receipt["result"] == expected, receipt
    assert clock.sent == ([(4242, signal.SIGTERM)] if expected == "stopped" else [])
    assert receipt.get("unknown", []) == ([4242] if expected == "unknown" else [])


@pytest.mark.parametrize("last, expected", [
    ("marks", "stopped"),                  # a job's process, started by a foreign one
    (b"PATH=/\0", "nothing left"),         # started without the marks: not the job's
    (b"", "unknown"),
])
def test_the_environment_of_the_parent_does_not_count_during_an_exec(
        monkeypatch, tmp_path, last, expected):
    """The exec ends right after the second read of the environment. Whoever asks the
    kernel only after such a read is told that a program runs, and believes that the
    parent's environment is its own."""
    reads = []

    def read(pid, marks):
        reads.append(pid)
        return b"HOME=/parent\0" if len(reads) <= 2 else marks if last == "marks" else last

    rec, clock = _environs(monkeypatch, tmp_path, read, pids=lambda: [] if clock.sent else [4242],
                           stat=lambda pid: STARTING if len(reads) < 2 else _stat(b"R"))
    receipt = job_scope.stop_left_over(rec)
    assert len(reads) > 2 and receipt["result"] == expected, receipt
    assert clock.sent == ([(4242, signal.SIGTERM)] if expected == "stopped" else [])
    assert receipt.get("unknown", []) == ([4242] if expected == "unknown" else [])


@pytest.mark.parametrize("stat, expected", [
    (_stat(b"R"), "nothing left"),         # runs its own program
    (_stat(b"S", job_scope.FORKED_NO_EXEC), "nothing left"),   # a subshell that waits
    (STARTING, "unknown"),
    (_stat(b"D", job_scope.FORKED_NO_EXEC), "unknown"),        # reads the program from disk
    (b"", "unknown"), (b"4242 (a) R 1", "unknown"), (b"4242 (a) R 1 1 1 0 -1 x", "unknown"),
])
def test_only_a_settled_process_without_the_marks_is_foreign(monkeypatch, tmp_path, stat, expected):
    rec, clock = _environs(monkeypatch, tmp_path, lambda pid, marks: b"HOME=/\0",
                           stat=lambda pid: stat)
    receipt = job_scope.stop_left_over(rec)
    assert receipt["result"] == expected, receipt
    assert receipt.get("unknown", []) == ([4242] if expected == "unknown" else [])
    assert not clock.sent and clock.now <= job_scope.ENV_WAIT_S + job_scope.POLL_S


def test_a_left_over_that_execs_before_its_signal_is_stopped_next_round(monkeypatch, tmp_path):
    reads = []

    def read(pid, marks):
        reads.append(pid)
        # SETTLE_S is 0: one sweep, then a sweep and the check right before TERM.
        return b"" if len(reads) == 3 else marks

    rec, clock = _environs(monkeypatch, tmp_path, read, pids=lambda: [] if clock.sent else [4242])
    monkeypatch.setattr(job_scope, "SETTLE_S", 0)
    receipt = job_scope.stop_left_over(rec)
    assert len(reads) > 3 and clock.sent == [(4242, signal.SIGTERM)]
    assert receipt["result"] == "stopped" and receipt["unknown_count"] == 0, receipt


@pytest.mark.parametrize("env, stat", [(b"", _stat()), (b"HOME=/\0", STARTING)])
@pytest.mark.parametrize("count", [1, 10, 200])
def test_all_unsettled_environments_share_one_wait(monkeypatch, tmp_path, count, env, stat):
    pids = list(range(5000, 5000 + count))
    rec, clock = _environs(monkeypatch, tmp_path, lambda pid, marks: env, pids=lambda: pids,
                           stat=lambda pid: stat)
    receipt = job_scope.stop_left_over(rec)
    assert receipt["result"] == "unknown" and receipt["unknown_count"] == count
    assert not clock.sent
    assert clock.now <= job_scope.ENV_WAIT_S + job_scope.POLL_S


def test_new_empty_environments_do_not_prolong_the_teardown(monkeypatch, tmp_path):
    """A left-over that ignores TERM and keeps starting such processes."""
    sweeps = []

    def pids():
        sweeps.append(5000 + len(sweeps))
        return [4242, sweeps[-1]]

    rec, clock = _environs(monkeypatch, tmp_path,
                           lambda pid, marks: marks if pid == 4242 else b"", pids=pids)
    receipt = job_scope.stop_left_over(rec)
    assert clock.sent == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
    # Only the last one still runs. The others were gone when they were read again.
    assert receipt["result"] == "unknown" and receipt["unknown"] == sweeps[-1:]
    # Each phase ends with the round that passes its deadline.
    assert clock.now <= (job_scope.SETTLE_S + job_scope.TERM_WAIT_S + job_scope.KILL_WAIT_S
                         + job_scope.ENV_WAIT_S + 2 * 0.5)


@pytest.mark.parametrize("output, expected", [
    ("7 %42 123 /tmp/a b\n", "%42"), ("7 %42\n", None),
    ("7 %42 123 /tmp/a\n8 %99 123 /tmp/a\n", None),
])
def test_launch_records_only_an_unambiguous_pane(tmp_path, monkeypatch, output, expected):
    from shantytown.tmux import Tmux

    rec = _rec(tmp_path)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(job_scope, "observe", lambda pid: {"scope": None})
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout=output))
    cli._record_job_scope(SimpleNamespace(root=tmp_path), SimpleNamespace(name=rec["name"]),
                          Tmux(), "s")
    entry = eph.read(tmp_path, rec["name"])["process_scope"]
    assert entry["scope"] is None and entry.get("pane_id") == expected
    assert entry.get("server_pid") == ("123" if expected else None)
    assert entry.get("socket_path") == ("/tmp/a b" if expected else None)


@pytest.mark.parametrize("changes, identity", [
    ({"pane_id": None}, b"TMUX_PANE=%0\0TMUX=/a,123,0"),
    ({"server_pid": None}, b"TMUX_PANE=%0\0TMUX=/a,123,0"),
    ({"socket_path": None}, b"TMUX_PANE=%0\0TMUX=/a,123,0"),
    ({}, b""),
    ({}, b"TMUX_PANE=%0"),
    ({}, b"TMUX=/a,123,0"),
    ({}, b"TMUX_PANE=%0\0TMUX=/a,456,0"),
    ({}, b"TMUX_PANE=%0\0TMUX=/b,123,0"),
    ({}, b"TMUX_PANE=%0\0TMUX=/a,123,0\0TMUX=/b,456,0"),
    ({}, b"TMUX_PANE=%0\0TMUX_PANE=%1\0TMUX=/a,123,0"),
    ({}, b"TMUX_PANE=bad\0TMUX=/a,123,0"),
    ({}, b"TMUX_PANE=%0\0TMUX=/a,123"),
])
def test_ambiguous_pane_is_named_and_spared(tmp_path, monkeypatch, changes, identity):
    entry = {"scope": None, "pane_id": "%0", "server_pid": "123", "socket_path": "/a"}
    rec = _rec(tmp_path, workspace=str(tmp_path / "checkout"), state=eph.ENDING,
               process_scope=entry | changes, result={"verdict": "done"})
    proc = tmp_path / "4242"
    proc.mkdir()
    env = [b"SHANTY_AGENT=" + rec["name"].encode(), b"TMPDIR=" + os.fsencode(eph.job_tmpdir(rec)),
           identity]
    (proc / "environ").write_bytes(b"\0".join(env))
    (proc / "stat").write_bytes(_stat())
    monkeypatch.setattr(job_scope, "Path", lambda path: tmp_path if path == "/proc" else proc)
    monkeypatch.setattr(panemem, "_cgroup_path_of_pid", lambda pid: "/user.slice")
    monkeypatch.setattr(job_scope, "_pin", lambda pid: pytest.fail("selected ambiguous target"))
    receipt = job_scope.stop_left_over(rec)
    assert receipt["result"] == "unknown" and receipt["unknown"] == [4242]
    assert receipt["unknown_count"] == 1 and receipt["count"] == 0
