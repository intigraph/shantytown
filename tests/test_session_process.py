"""The job record names its session process, exactly or not at all."""
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import stat as stat_mode
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, job_launch, job_scope, macos_processes, mcp_limits
from shantytown import session_process as sp
from shantytown.protocols import Agent
from tests.test_ephemeral import _rec

BOOT = "0b7c1f3e-5a62-4d0e-9c1b-2f6f0a4d9e11"
on_macos = pytest.mark.skipif(sys.platform != "darwin", reason="reads the macOS kernel")


def _proc(tmp_path, pid=77, name="bash", start=4242, boot=BOOT + "\n"):
    """A /proc with one process. Fields 3 to 21 are distinct, so an off-by-one shows."""
    proc = tmp_path / "proc"
    (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    (proc / str(pid) / "stat").write_text(
        f"{pid} ({name}) S " + " ".join(str(n) for n in range(4, 22)) + f" {start} 23 24\n")
    (proc / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
    (proc / "sys/kernel/random/boot_id").write_text(boot)
    return proc


def _linux(proc, pid="77"):
    return sp.read(pid, platform="linux", proc=proc)


@pytest.mark.parametrize("name", ["bash", "a) (b", ") S 1 2 (", "x y)"])
def test_the_start_time_is_field_22_whatever_the_program_is_called(tmp_path, name):
    assert _linux(_proc(tmp_path, name=name)) == {"pid": 77, "start": 4242, "boot": BOOT}


def test_a_reused_pid_is_another_process(tmp_path):
    """Same pid, same boot, other start time: the recorded value must not match."""
    first = _linux(_proc(tmp_path, start=4242))
    second = _linux(_proc(tmp_path, start=9000))
    assert first["pid"] == second["pid"] and first["boot"] == second["boot"]
    assert first != second


@pytest.mark.parametrize("damage", [
    dict(start=0), dict(start="x"), dict(boot=""), dict(boot="not-a-boot-id\n")])
def test_a_malformed_value_is_refused_not_recorded_in_part(tmp_path, damage):
    with pytest.raises(ValueError):
        _linux(_proc(tmp_path, **damage))


@pytest.mark.parametrize("pid", [None, "", "0", "1", "-5", "7x"])
def test_no_usable_pid_is_refused(tmp_path, pid):
    with pytest.raises(ValueError):
        _linux(_proc(tmp_path), pid)


# --- macOS, with a substitute kernel and against the real one -------------------------------

class _Lib:
    """proc_pidinfo(PROC_PIDTBSDINFO) as <sys/proc_info.h> lays it out."""

    def __init__(self, pid=77, seconds=1_800_000_000, micros=250_001, size=136):
        raw = bytearray(136)
        raw[12:16] = pid.to_bytes(4, "little")
        raw[120:128] = seconds.to_bytes(8, "little")
        raw[128:136] = micros.to_bytes(8, "little")
        self.raw, self.size = bytes(raw), size

    def proc_pidinfo(self, pid, flavor, arg, buf, size):
        assert (flavor, size) == (3, 136)
        buf.raw = self.raw
        return self.size


def _sysctl(out=BOOT.upper() + "\n", rc=0):
    def run(argv, **_kw):
        assert argv == ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
        return subprocess.CompletedProcess(argv, rc, out, "")
    return run


def test_macos_records_microseconds_and_the_boot_session():
    got = sp.read("77", platform="darwin", libproc=macos_processes.Libproc(_Lib()), run=_sysctl())
    assert got == {"pid": 77, "start": 1_800_000_000_250_001, "boot": BOOT.upper()}


@pytest.mark.parametrize("lib, run", [
    (_Lib(size=0), _sysctl()), (_Lib(size=64), _sysctl()), (_Lib(pid=78), _sysctl()),
    (_Lib(seconds=0), _sysctl()), (_Lib(micros=1_000_000), _sysctl()),
    (_Lib(), _sysctl(rc=1)), (_Lib(), _sysctl(out="\n")),
])
def test_macos_refuses_what_the_kernel_did_not_fully_answer(lib, run):
    with pytest.raises((OSError, ValueError, macos_processes.Gone)):
        sp.read("77", platform="darwin", libproc=macos_processes.Libproc(lib), run=run)


@on_macos
def test_macos_agrees_with_ps():
    shown = subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], text=True,
                           capture_output=True, check=True, env={"LC_ALL": "C", "TZ": "UTC"}).stdout
    import calendar
    started = calendar.timegm(time.strptime(shown.strip(), "%a %b %d %H:%M:%S %Y"))
    assert sp.read(os.getpid())["start"] // 1_000_000 == started


# --- the launch -----------------------------------------------------------------------------

class _Started(Exception):
    """The launcher reached the start of the agent program."""


def _launch(root, rec, monkeypatch, pids, *, reuse=False,
            binding=("spec", "digest")):
    """Run the real launch seam up to the agent start; return the record at that moment."""
    monkeypatch.setattr(cli, "_administrator_launch", lambda *a: False)
    monkeypatch.setattr(cli.quiet_time_mod, "read", lambda *a: SimpleNamespace(held=False))
    monkeypatch.setattr(job_launch, "for_card", lambda *a: binding)
    for name in ("_window_launch_gate", "_host_start_refusal", "_peer_job_refusal",
                 "_job_trust_guard"):
        monkeypatch.setattr(cli, name, lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda *a, **kw: "")
    monkeypatch.setattr(cli.harness_mod, "require_role_harness", lambda *a, **kw: None)
    monkeypatch.setattr(cli.harness_mod, "name_for", lambda *a, **kw: "claude")
    at_start = []

    def start(*_a):
        at_start.append(eph.read(root, rec["name"]))
        raise _Started

    pids = iter(pids)
    # Both recorders inspect the same pane until tmux replaces it.
    def new_pane(*a, **kw):
        panes.pid = next(pids)

    panes = SimpleNamespace(new_session=new_pane, respawn=new_pane,
                            pane_pid=lambda session: panes.pid)
    monkeypatch.setattr(job_scope, "observe", lambda pid: {"scope": None, "reason": "test pane"})
    runtime = SimpleNamespace(compose=lambda *a: "never executed", start=start)
    with pytest.raises(_Started):
        cli._launch_admitted(SimpleNamespace(root=root),
                             Agent(rec["name"], role="worker", harness="claude"),
                             panes, runtime, reuse_session=reuse)
    return at_start[0]


@pytest.fixture
def shells():
    """Real processes, as the shell of a pane is one."""
    running = []

    def start(argv=("sleep", "60")):
        running.append(subprocess.Popen(list(argv)))
        return running[-1].pid
    yield start
    for process in running:
        process.kill()
        process.wait()


def test_unversioned_record_stays_readable_without_migration(tmp_path):
    rec = _rec(tmp_path)
    path = eph.record_path(tmp_path, rec["name"])
    rec.pop("identity_version")
    original = json.dumps(rec)
    path.write_text(original)
    assert eph.read(tmp_path, rec["name"]) == json.loads(original)
    assert path.read_text() == original


def _published_identity(path, name, state):
    for entry, mode in ((path, 0o600), (path.parent, 0o700)):
        info = entry.stat()
        assert info.st_uid == os.geteuid()
        assert stat_mode.S_IMODE(info.st_mode) == mode
    record = json.loads(path.read_text())
    assert type(record["identity_version"]) is int
    assert record["identity_version"] == 1
    assert record["name"] == name
    assert record["state"] == state
    return record


def test_a_launch_names_the_real_process_before_the_agent_starts(tmp_path, monkeypatch, shells):
    rec, pid = _rec(tmp_path), shells()
    name = rec["name"]
    path = tmp_path / "ephemeral" / f"{name}.json"
    _published_identity(path, name, "launching")
    at_start = _launch(tmp_path, rec, monkeypatch, [str(pid)])
    got = _published_identity(path, name, "launching")["session_process"]
    assert at_start["session_process"] == got
    assert isinstance(got, dict)
    assert type(got["pid"]) is int
    assert type(got["start"]) is int
    assert isinstance(got["boot"], str)
    assert got["pid"] == pid
    if sys.platform.startswith("linux"):        # read again here, by another route
        stat = Path(f"/proc/{pid}/stat").read_text()
        assert got["start"] == int(stat[stat.rindex(")") + 2:].split()[19])
        assert got["boot"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if sys.platform != "darwin":
        assert at_start.pop("process_scope") == {"scope": None, "reason": "test pane"}
    # The rest of the record is untouched, and the job goes live with the field.
    assert {k: v for k, v in at_start.items() if k != sp.FIELD} == json.loads(json.dumps(rec))
    monkeypatch.setattr(eph, "run_step", lambda *a, **kw: None)
    eph.mark_live(tmp_path, rec["name"])
    live = _published_identity(path, name, "live")
    assert live["session_process"] == got
    live.pop("identity_version")
    eph.write(tmp_path, dict(live, state=eph.ENDING))
    assert _published_identity(path, name, "ending")["session_process"] == got
    eph.write(tmp_path, dict(live, state=eph.DONE))
    _published_identity(path, name, "done")


@pytest.mark.linux_only("/proc process inspection")
def test_a_real_program_name_with_brackets_and_spaces(tmp_path, monkeypatch, shells):
    program = tmp_path / "a) (b"
    shutil.copy(shutil.which("sleep"), program)
    program.chmod(0o755)
    pid = shells([str(program), "60"])
    # Immediately after Popen, procfs can still show the parent's Python name.
    stat = Path(f"/proc/{pid}/stat")
    expected = f"{pid} ({program.name}) "
    deadline = time.monotonic() + 3
    while not (record := stat.read_text()).startswith(expected):
        if time.monotonic() >= deadline:
            pytest.fail(f"Expected {expected!r} in {stat}, got {record!r}")
        time.sleep(0.01)
    got = _launch(tmp_path, _rec(tmp_path), monkeypatch, [str(pid)])[sp.FIELD]
    ps = subprocess.run(["ps", "-o", "etimes=", "-p", str(pid)], capture_output=True, text=True)
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    age = uptime - got["start"] / os.sysconf("SC_CLK_TCK")
    assert abs(age - int(ps.stdout)) < 3


@pytest.mark.parametrize("pid", [None, "gone"])
def test_an_unreadable_process_leaves_the_field_out_and_the_launch_goes_on(
        tmp_path, monkeypatch, capsys, shells, pid):
    if pid == "gone":
        child = subprocess.Popen(["true"])
        child.wait()
        pid = str(child.pid)
    rec = _rec(tmp_path)
    at_start = _launch(tmp_path, rec, monkeypatch, [pid])       # the agent was started
    assert sp.FIELD not in at_start
    lines = [x for x in capsys.readouterr().err.splitlines() if "session process NOT recorded" in x]
    assert len(lines) == 1 and rec["name"] in lines[0]


def test_a_pane_reader_that_fails_does_not_stop_the_launch(tmp_path, capsys):
    rec = _rec(tmp_path)

    def broken(session):
        raise subprocess.TimeoutExpired("tmux", 3)
    sp.record(tmp_path, rec["name"], SimpleNamespace(pane_pid=broken), "s")
    sp.record(tmp_path, rec["name"], SimpleNamespace(), "s")
    assert capsys.readouterr().err.count("NOT recorded") == 2
    assert eph.read(tmp_path, rec["name"]) == json.loads(json.dumps(rec))


def test_a_launch_that_holds_the_ledger_lock_warns_and_does_not_hang(
        tmp_path, monkeypatch, capsys, shells):
    rec, pid = _rec(tmp_path), shells()

    def hung(*_a):
        # Not an Exception: record() swallows those, and the hang would pass.
        pytest.fail("the launch waits for the ledger lock it holds itself")
    before = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)
    try:
        with eph.lock(tmp_path):
            at_start = _launch(tmp_path, rec, monkeypatch, [str(pid)])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
    assert sp.FIELD not in at_start
    err = capsys.readouterr().err
    assert err.count("session process NOT recorded") == 1 and "ledger lock" in err


@pytest.mark.parametrize("state", [eph.LAUNCHING, eph.LIVE])
def test_a_relaunch_replaces_the_value(tmp_path, monkeypatch, shells, state):
    rec, one, two = _rec(tmp_path, state=state), shells(), shells()
    first = _launch(tmp_path, rec, monkeypatch, [str(one)])[sp.FIELD]
    second = _launch(tmp_path, rec, monkeypatch, [str(two)], reuse=True)[sp.FIELD]
    assert (first["pid"], second["pid"]) == (one, two)


def test_a_relaunch_that_cannot_be_read_drops_the_old_value(tmp_path, monkeypatch, shells):
    rec = _rec(tmp_path)
    assert sp.FIELD in _launch(tmp_path, rec, monkeypatch, [str(shells())])
    assert sp.FIELD not in _launch(tmp_path, rec, monkeypatch, [None], reuse=True)


def test_the_second_pane_of_one_launch_is_the_one_recorded(tmp_path, monkeypatch, shells):
    """The launcher replaces a pane that did not get its own scope, once."""
    one, two = shells(), shells()
    tries = []

    def prepare(*_a):
        tries.append(1)
        if len(tries) == 1:
            raise mcp_limits.PaneScopeUnsettled("not exclusive")
    monkeypatch.setattr(mcp_limits, "prepare_launch", prepare)
    # Only a job without a protected launch binding takes this path.
    at_start = _launch(tmp_path, _rec(tmp_path, job="triage"), monkeypatch,
                       [str(one), str(two)], binding=None)
    assert len(tries) == 2 and at_start[sp.FIELD]["pid"] == two


@pytest.mark.parametrize("state", [eph.ENDING, eph.DONE])
def test_an_ending_job_and_a_crew_member_are_left_alone(tmp_path, state):
    rec = _rec(tmp_path, state=state)
    panes = SimpleNamespace(pane_pid=lambda s: str(os.getpid()))
    sp.record(tmp_path, rec["name"], panes, "s")
    assert sp.FIELD not in eph.read(tmp_path, rec["name"])
    sp.record(tmp_path, "ellie", SimpleNamespace(), "s")          # reads nothing, says nothing


# --- the readers of the record --------------------------------------------------------------

@pytest.mark.parametrize("field", [True, False])
def test_the_readers_take_a_record_with_and_without_the_field(tmp_path, field):
    rec = _rec(tmp_path, workspace=str(tmp_path / "ws"))
    if field:
        rec[sp.FIELD] = {"pid": 77, "start": 4242, "boot": BOOT}
        eph.write(tmp_path, rec)
    name = rec["name"]
    assert [r["name"] for r in eph.live(tmp_path)] == [name]
    eph.on_stop(tmp_path, name, None, 0)
    # The present check still asks tmux; the recorded pid gives nobody a job.
    assert eph.inside_ephemeral(tmp_path, cwd=tmp_path, ancestors=[77],
                                pane_pid=lambda s: None) is None
    assert any(name in line for line in eph.render(eph.records(tmp_path), 0))
    eph.record_result(tmp_path, name, "done", "ok", "reported", 1.0)
    eph.teardown(tmp_path, name, kill_session=lambda s: None, now=2.0)
    ended = eph.read(tmp_path, name)
    assert ended["state"] == eph.DONE and (sp.FIELD in ended) is field
    from shantytown import ephemeral_archive
    ephemeral_archive.move(tmp_path, ended)
    assert name not in eph.hot_names(tmp_path)
    assert eph.read(tmp_path, name) == ended
