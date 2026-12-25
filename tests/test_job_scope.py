"""A finished job's left-over processes are stopped, in that job's scope only.

The first group runs real processes in real transient scopes of the user's
systemd manager, and is skipped where there is none. The second group needs no
systemd and covers what must never select a target.
"""
import functools
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, job_scope, panemem
from test_ephemeral import _rec

RUNTIME = Path(f"/run/user/{os.getuid()}") if hasattr(os, "getuid") else Path("/nonexistent")
SOURCE = str(Path(__file__).resolve().parents[1])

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
    def __init__(self, base):
        self.base = base
        base.mkdir()
        self.unit, argv = _in_scope(sys.executable, "-c", PANE, str(base), SOURCE)
        self.process = subprocess.Popen(argv, env=_user_env(), start_new_session=True)
        assert _until((base / "ready").exists), "the pane did not start"
        self.pid = self.process.pid
        self.children = [int((base / f"{k}.pid").read_text()) for k in ("polite", "stubborn")]

    def kill(self, _session=None):
        """What killing the tmux session does: the pane's process group."""
        os.killpg(self.pid, signal.SIGKILL)
        self.process.wait(timeout=10)

    def alive(self):
        return [_alive(pid) for pid in self.children]


@pytest.fixture
def pane(tmp_path):
    if why := _no_scopes():
        pytest.skip(why)
    panes = []

    def start(name):
        panes.append(Pane(tmp_path / name))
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


# --- no systemd needed ---------------------------------------------------------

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


def _fake_scope(monkeypatch, pids):
    monkeypatch.setattr(job_scope, "_left", lambda path: list(pids))
    for name in ("SETTLE_S", "TERM_WAIT_S", "KILL_WAIT_S"):
        monkeypatch.setattr(job_scope, name, 0.1)
    return {"state": eph.ENDING, "result": {"verdict": "done"},
            "process_scope": {"scope": GOOD, "cgroup": _path(GOOD)}}


def test_a_process_that_survives_is_reported_and_not_called_stopped(monkeypatch):
    rec = _fake_scope(monkeypatch, [4242])
    monkeypatch.setattr(job_scope, "_signal", lambda pid, path, sig: False)
    receipt = job_scope.stop_left_over(rec)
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


def test_the_receipt_names_the_program_without_its_arguments(tmp_path):
    script = tmp_path / "suite.test.py"
    script.write_text("import time; time.sleep(60)")
    shown = subprocess.Popen([sys.executable, str(script), "--token", "s3cret"])
    hidden = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "s3cret"])
    try:
        if not Path(f"/proc/{shown.pid}/cmdline").exists():
            pytest.skip("no /proc")
        assert _until(lambda: job_scope._describe(shown.pid).endswith(f" {script}"))
        assert "s3cret" not in job_scope._describe(shown.pid)
        assert _until(lambda: "python" in job_scope._describe(hidden.pid))
        assert " " not in job_scope._describe(hidden.pid)
    finally:
        for process in (shown, hidden):
            process.kill()
            process.wait()
