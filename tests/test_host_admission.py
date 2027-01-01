"""Host CPU, disk IO and memory hold new work on every start path, and never lose it."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from shantytown import cli, config, host_admission, hostcpu, hostmem, panemem, recruit
from shantytown import ephemeral as eph
from shantytown.protocols import Agent
from test_ephemeral import NOW, _st, store  # noqa: F401

TOML = ("[ephemeral]\nmax_agents = 9\nunattended = false\nrequire_verified_identity = true\n"
        "recruit = false\n[hostcpu]\npressure_pct = 40\nclear_pct = 30\n"
        "[hostmem]\nfloor_gib = 24\n")
IO_TOML = TOML + "[hostio]\npressure_pct = 60\nclear_pct = 50\n"
TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--item")


class Host:
    """The kernel files, rewritten between admissions."""

    def __init__(self, tmp_path, monkeypatch):
        self.psi, self.mem = tmp_path / "psi", tmp_path / "meminfo"
        self.io_psi = tmp_path / "psi-io"
        monkeypatch.setattr(hostcpu, "IO_PRESSURE", self.io_psi)
        monkeypatch.setattr(hostcpu, "PRESSURE", self.psi)
        monkeypatch.setattr(hostmem, "MEMINFO", self.mem)
        monkeypatch.delenv("SHANTY_HOSTMEM_FLOOR_GIB", raising=False)
        self.cpu(2, 2)
        self.io(3, 3)
        self.ram(50)

    def cpu(self, avg60, avg300):
        self._psi(self.psi, avg60, avg300)

    def io(self, avg60, avg300):
        self._psi(self.io_psi, avg60, avg300)

    def _psi(self, path, avg60, avg300):
        path.write_text(f"some avg10=99.00 avg60={avg60:.2f} avg300={avg300:.2f} total=1\n"
                        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")

    def ram(self, gib):
        self.mem.write_text(f"MemTotal: {62 * 1024 ** 2} kB\nMemAvailable: {gib * 1024 ** 2} kB\n")


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


@pytest.fixture
def pool(store, host, monkeypatch):  # noqa: F811
    root, panes, launched = store
    (root / "shantytown.toml").write_text(TOML)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    kicks = []
    monkeypatch.setattr(eph, "kick_drain", lambda r, **k: kicks.append(r) or True)
    return SimpleNamespace(root=root, panes=panes, launched=launched, host=host, kicks=kicks)


# --- the rule ---------------------------------------------------------------------

@pytest.mark.parametrize("avg60, avg300, holds", [
    (67, 65, True),      # the motivating host
    (80, 10, False),     # one short burst
    (35, 45, True),      # inside the band after a hold: stays held
    (29, 60, False),     # the last minute cleared
    (39, 39, False),     # both under the limit
])
def test_the_two_windows_decide(avg60, avg300, holds):
    v = hostcpu.check(hostcpu.Limits(40, 30), hostcpu.Reading(avg60, avg300))
    assert bool(v.refusal) is holds


def test_a_refusal_names_reading_limit_and_clearing_condition(host):
    host.cpu(67, 65)
    host.ram(5)
    why = host_admission.read(config.Config(
        hostcpu=hostcpu.Limits(40, 30), hostmem=hostmem.Limits(floor_gib=24))).refusal
    assert "67% of the last 60s and 65% of the last 300s, limit 40%" in why
    assert "clears when either falls below 30%" in why
    assert "5.0 GiB available" in why and "clears at 24.0 GiB available" in why


@pytest.mark.parametrize("text", ["", "some avg60=x avg300=1\n", "some avg10=1.0\n",
                                  "some avg60=nan avg300=1\n", "full avg60=1 avg300=1\n"])
def test_a_malformed_signal_is_lost_not_zero(tmp_path, text):
    path = tmp_path / "psi"
    path.write_text(text)
    v = hostcpu.check(hostcpu.Limits(40), hostcpu.read(path))
    assert not v.refusal and "SIGNAL LOST" in v.alarm and v.line().startswith("cpu lost")


@pytest.mark.parametrize("bad", ["pressure_pct = 0", "pressure_pct = 101", "pressure_pct = true",
                                 "clear_pct = 10", "pressure_pct = 40\nclear_pct = 50",
                                 "pressure_pct = 40\nsettle_seconds = 121", "presure_pct = 40"])
def test_config_refuses_limits_it_cannot_honour(tmp_path, bad):
    (tmp_path / "shantytown.toml").write_text(f"[hostcpu]\n{bad}\n")
    with pytest.raises(config.ConfigError, match="hostcpu"):
        config.load(tmp_path)


def test_off_unless_configured(tmp_path, host):
    host.cpu(100, 100)
    (tmp_path / "shantytown.toml").write_text("")
    before = set(tmp_path.iterdir())
    v = host_admission.read(config.load(tmp_path))
    assert set(tmp_path.iterdir()) == before
    assert not v.active and not v.refusal and v.lines() == [] and v.wire() == {}


# --- disk IO, the second pressure limit ---------------------------------------------

def _both(cpu=hostcpu.Limits(40, 30), io=hostcpu.Limits(60, 50)):
    return config.Config(hostcpu=cpu, hostio=io)


def test_io_hold_survives_reloading_until_both_windows_clear(tmp_path, host):
    (tmp_path / "shantytown.toml").write_text(IO_TOML)

    def sample(short, long):
        host.io(short, long)
        return host_admission.read(config.load(tmp_path)).refusal

    assert not sample(49, 49)
    assert not sample(55, 55)
    assert sample(70, 65)
    assert sample(55, 55)
    assert sample(49, 50)
    assert sample(50, 49)
    host.cpu(67, 65)
    why = sample(49, 49)
    assert "CPU high" in why and "disk IO" not in why
    host.cpu(2, 2)
    assert not sample(55, 55)


def test_io_hold_survives_one_failed_state_read(tmp_path, host, monkeypatch):
    (tmp_path / "shantytown.toml").write_text(IO_TOML)
    cfg = config.load(tmp_path)

    def sample(short, long):
        host.io(short, long)
        return host_admission.pressure_refusal(cfg)

    assert not sample(49, 49)
    fdopen = os.fdopen

    def fail_read(size):
        raise OSError("transient state read failure")

    def open_with_failed_read(*args, **kwargs):
        state = fdopen(*args, **kwargs)
        state.read = fail_read
        return state

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", open_with_failed_read)
        assert sample(70, 65)
    assert sample(55, 55)
    assert sample(49, 50)
    assert sample(50, 49)
    assert not sample(49, 49)
    assert not sample(55, 55)


def test_unknown_io_state_requires_a_clear_reading(tmp_path, host):
    (tmp_path / "shantytown.toml").write_text(IO_TOML)
    cfg = config.load(tmp_path)
    state = tmp_path / "hostio.state"
    host.io(55, 55)
    assert host_admission.pressure_refusal(cfg)
    for damage in (lambda: state.unlink(), lambda: state.write_bytes(b"\xff")):
        host.io(49, 49)
        assert not host_admission.pressure_refusal(cfg)
        damage()
        host.io(55, 55)
        assert host_admission.read(cfg).refusal


@pytest.mark.parametrize("make_unusable", [os.mkdir, os.mkfifo])
def test_unavailable_io_state_holds_unless_both_windows_clear(tmp_path, host, make_unusable):
    (tmp_path / "shantytown.toml").write_text(IO_TOML)
    cfg = config.load(tmp_path)
    make_unusable(tmp_path / "hostio.state")
    host.io(55, 55)
    assert host_admission.read(cfg).refusal
    host.io(49, 49)
    assert not host_admission.read(cfg).refusal


@pytest.mark.parametrize("cpu, io, holding", [
    ((5, 5), (70, 65), {"disk IO"}),      # the disk is the bottleneck, the CPU is calm
    ((67, 65), (5, 5), {"CPU"}),
    ((67, 65), (70, 65), {"CPU", "disk IO"}),
    ((5, 5), (5, 5), set()),
    ((5, 5), (55, 70), {"disk IO"}),      # one window over the limit, both above clear
    ((5, 5), (55, 20), set()),            # in the band after calm: stays admitted
    ((5, 5), (45, 70), set()),            # one calm window prevents a new hold
    ((5, 5), (45, 45), set()),            # its own limit, not the CPU's 40%
])
def test_either_pressure_limit_holds_and_is_named(tmp_path, host, cpu, io, holding):
    (tmp_path / "shantytown.toml").write_text(IO_TOML)
    cfg = config.load(tmp_path)
    assert not host_admission.read(cfg).refusal
    host.cpu(*cpu)
    host.io(*io)
    why = host_admission.read(cfg).refusal
    assert {n for n in ("CPU", "disk IO") if f"host {n} high" in why} == holding
    assert host_admission.pressure_refusal(cfg) == why


def test_an_io_refusal_names_reading_limit_and_clearing_condition(host):
    host.io(70, 65)
    why = host_admission.read(_both()).refusal
    assert "waited for the disk 70% of the last 60s and 65% of the last 300s, limit 60%" in why
    assert "clears when both fall below 50%" in why


def test_io_pressure_changes_nothing_until_it_is_configured(host):
    host.cpu(5, 5)
    host.io_psi.unlink()                  # not even read: no alarm
    before = host_admission.read(_both(io=hostcpu.Limits()))
    host.io(100, 100)
    v = host_admission.read(_both(io=hostcpu.Limits()))
    assert v == before and not v.refusal and v.alarms == []
    assert len(v.lines()) == 1 and set(v.wire()) == {"cpu"}


def test_io_is_a_limit_without_a_cpu_limit(host):
    host.cpu(100, 100)
    host.io(70, 65)
    v = host_admission.read(_both(cpu=hostcpu.Limits()))
    assert v.active and "host disk IO high" in v.refusal and "CPU high" not in v.refusal


@pytest.mark.parametrize("text", [None, "", "some avg60=x avg300=1\n"])
def test_a_lost_io_signal_admits_loudly_and_does_not_mask_the_cpu(host, text):
    host.io_psi.unlink() if text is None else host.io_psi.write_text(text)
    v = host_admission.read(_both())
    assert not v.refusal and v.wire()["io"]["state"] == "lost"
    (alarm,) = v.alarms
    assert "hostio SIGNAL LOST" in alarm and "UNGOVERNED by disk IO" in alarm
    assert v.lines()[1].startswith("disk-io lost")
    host.cpu(67, 65)
    assert "host CPU high" in host_admission.read(_both()).refusal


@pytest.mark.parametrize("bad", ["clear_pct = 10", "pressure_pct = 0", "presure_pct = 40",
                                 "pressure_pct = 40\nclear_pct = 50"])
def test_config_refuses_io_limits_and_names_their_table(tmp_path, bad):
    (tmp_path / "shantytown.toml").write_text(f"[hostio]\n{bad}\n")
    with pytest.raises(config.ConfigError, match=r"\[hostio\]"):
        config.load(tmp_path)


def test_the_longer_settle_time_of_the_two_limits_applies():
    jobs = [{"spawned_at": 100}]
    assert host_admission.settle_wait(
        _both(hostcpu.Limits(40, 30, 10), hostcpu.Limits(60, 50, 30)), jobs, 105) == 25
    assert host_admission.settle_wait(
        _both(hostcpu.Limits(), hostcpu.Limits(60, 50, 30)), jobs, 105) == 25
    assert host_admission.settle_wait(_both(), jobs, 105) == 0


def test_disk_io_queues_a_spawn_leaves_running_jobs_and_drains_once_clear(pool, capsys):
    (pool.root / "shantytown.toml").write_text(IO_TOML)
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    (running,) = eph.live(pool.root)
    assert running["host_admission"]["io"]["avg60"] == 3
    pool.host.io(70, 65)
    capsys.readouterr()
    assert _st(pool.root, *TASK, "it-2") == cli.OK
    out = capsys.readouterr().out
    assert "QUEUED q-" in out and "host disk IO high" in out
    assert _st(pool.root, "--drain") == cli.OK
    assert [r["name"] for r in eph.live(pool.root)] == [running["name"]]
    assert _st(pool.root, "--pool", "status") == cli.OK
    out = capsys.readouterr().out
    assert "cpu ok pressure 2% 60s/2% 300s, holds at 40%" in out
    assert "disk-io high pressure 70% 60s/65% 300s, holds at 60%, clears below 50%" in out
    for sample in ((55, 55), (5, 60)):
        pool.host.io(*sample)
        assert _st(pool.root, "--drain") == cli.OK
        assert len(eph.live(pool.root)) == 1 and len(eph.tickets(pool.root)) == 1
    pool.host.io(49, 49)
    assert _st(pool.root, "--drain") == cli.OK
    assert len(eph.live(pool.root)) == 2 and eph.tickets(pool.root) == []


# --- ephemeral spawn, queue and drain -----------------------------------------------

@pytest.mark.parametrize("squeeze, names", [(lambda h: h.cpu(67, 65), "host CPU high"),
                                            (lambda h: h.ram(5), "hostmem FLOOR")])
def test_a_busy_host_queues_the_spawn_and_launches_it_once_clear(pool, capsys, squeeze, names):
    squeeze(pool.host)
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    out = capsys.readouterr().out
    assert "QUEUED q-" in out and names in out
    assert _st(pool.root, "--drain") == cli.OK
    assert names in capsys.readouterr().err
    assert pool.launched == [] and len(eph.tickets(pool.root)) == 1
    reap = cli._parse_args(["--root", str(pool.root), "agent", "spawn", "--reap"])
    cli._spawn_reap(reap, quiet=True)
    assert pool.kicks == []                      # still held: tend starts no drain
    pool.host.cpu(5, 5)
    pool.host.ram(50)
    cli._spawn_reap(reap, quiet=True)
    assert pool.kicks                            # the existing tend event, not a poller
    assert _st(pool.root, "--drain") == cli.OK
    assert len(pool.launched) == 1 and eph.tickets(pool.root) == []


def test_a_calm_host_admits_and_records_the_reading(pool):
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    (rec,) = eph.live(pool.root)
    assert rec["host_admission"]["cpu"]["avg60"] == 2
    assert rec["host_admission"]["memory"]["available_gib"] == 50


def test_a_lost_signal_admits_with_an_alarm(pool, capsys):
    pool.host.psi.unlink()
    pool.host.mem.unlink()
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    err = capsys.readouterr().err
    assert len(pool.launched) == 1
    assert "hostcpu SIGNAL LOST" in err and "hostmem SIGNAL LOST" in err


def test_the_override_needs_a_reason_launches_and_is_recorded(pool, capsys):
    pool.host.cpu(67, 65)
    assert _st(pool.root, *TASK, "it-1", "--despite-host", " ") == cli.REFUSED
    assert _st(pool.root, *TASK, "it-1", "--despite-host", "P0 incident") == cli.OK
    (rec,) = eph.live(pool.root)
    assert rec["preflight_overrides"] == {"host": "P0 incident"}


def test_a_drain_under_pressure_launches_only_the_overridden_ticket(pool):
    pool.host.cpu(67, 65)
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    # A paused pool queues the override too; it must still beat the hold later.
    eph.set_pool(pool.root, actor="boss", now=NOW, paused=True)
    assert _st(pool.root, *TASK, "it-2", "--despite-host", "P0 incident") == cli.OK
    eph.set_pool(pool.root, actor="boss", now=NOW, paused=False)
    assert _st(pool.root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(pool.root)] == ["it-2"]
    assert [t["item"] for t in eph.tickets(pool.root)] == ["it-1"]


def test_a_drain_reads_again_before_every_launch(pool):
    pool.host.cpu(67, 65)
    for n in range(4):
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    pool.host.cpu(5, 5)
    pool.panes.behaviour["during"] = lambda a: pool.host.cpu(90, 41)   # the first job lands
    assert _st(pool.root, "--drain") == cli.OK
    assert len(pool.launched) == 1 and len(eph.tickets(pool.root)) == 3


def test_a_drain_lets_the_last_launch_settle_before_reading(pool, monkeypatch):
    pool.host.cpu(67, 65)
    for n in range(3):
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    pool.host.cpu(5, 5)
    (pool.root / "shantytown.toml").write_text(
        TOML.replace("clear_pct = 30", "clear_pct = 30\nsettle_seconds = 30"))
    waits = []

    def sleep(seconds):
        if seconds < 1:
            return                   # subprocess polling, not the settle wait
        waits.append(seconds)
        pool.host.cpu(90, 41)        # the load of the first job shows up while waiting
    monkeypatch.setattr(cli.time, "sleep", sleep)
    assert _st(pool.root, "--drain") == cli.OK
    assert len(pool.launched) == 1 and len(eph.tickets(pool.root)) == 2
    assert len(waits) == 1 and 0 < waits[0] <= 30


def test_a_refused_retry_leaves_the_running_job_alone(pool, capsys):
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    (rec,) = eph.live(pool.root)
    pool.host.cpu(67, 65)
    assert _st(pool.root, "--retry", rec["name"]) == cli.REFUSED
    assert "the original job is unchanged" in capsys.readouterr().err
    assert [r["name"] for r in eph.live(pool.root)] == [rec["name"]]


def test_recruitment_reads_nothing_while_the_host_is_busy(pool):
    pool.host.cpu(67, 65)
    cfg = config.load(pool.root)
    a = SimpleNamespace(root=pool.root)
    got = recruit.fill(pool.root, cfg.ephemeral, read_ready=lambda: pytest.fail("read"),
                       admits=None, pr_heads=None, log=lambda _: None,
                       disk_hold=lambda: cli._launch_hold(a, cfg.ephemeral, cfg))
    assert "held by the host (host CPU high" in got.reason


def test_an_apply_is_never_held_by_host_pressure(pool, monkeypatch):
    # It refuses overrides, and may be the fix for the pressure.
    pool.host.cpu(67, 65)
    seen = []

    def plan(req, **kw):
        seen.append((req.job, kw["pressure"]))
        raise eph.Refused("stop here")
    monkeypatch.setattr(eph, "plan", plan)
    from shantytown import job_apply
    monkeypatch.setattr(job_apply, "require_merged", lambda *a, **k: None)
    _st(pool.root, "--ephemeral", "--job", "apply", "--item", "it-1", "--repo", "o/n",
        "--ref", "a" * 40, "--limit", "h", "--tags", "t")
    _st(pool.root, *TASK, "it-2")
    assert dict(seen).get("apply", "") == "" and "host CPU high" in dict(seen)["task"]


# --- crew starts ----------------------------------------------------------------------

@pytest.fixture
def crew(pool, monkeypatch):
    for name in ("ian", "boss2"):
        (pool.root / "crew" / f"{name}.json").write_text(json.dumps(
            {"role": "worker", "pane": f"st-{name}", "reports_to": "boss"}))
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda *a, **k: "")

    class Runtime:
        def compose(self, card):
            raise cli.SettingsError("reached compose")
    monkeypatch.setattr(cli.harness_mod, "require_role_harness", lambda *a, **k: None)

    def start(cmd, name="ian", **kw):
        a = SimpleNamespace(root=pool.root, registry="files", cmd=cmd, agent=name,
                            despite_host=kw.pop("despite_host", None))
        card = cli._registry(a).get(name)
        assert cli._launch_admitted(a, card, pool.panes, Runtime(), dry_run=True,
                                    **kw) == cli.REFUSED
        return a._startup_failure
    return start


@pytest.mark.parametrize("cmd", ["new", "start", "attach"])
def test_a_crew_start_is_held_and_the_override_says_why(pool, crew, cmd, capsys):
    assert "reached compose" in crew(cmd)
    pool.host.cpu(67, 65)
    assert "host CPU high" in crew(cmd) and "--despite-host REASON" in crew(cmd)
    capsys.readouterr()
    assert "reached compose" in crew(cmd, despite_host="incident")
    assert "(incident)" in capsys.readouterr().err
    pool.host.cpu(5, 5)
    pool.host.ram(5)
    assert "hostmem FLOOR" in crew(cmd)


def test_replacing_or_restoring_an_agent_is_never_held(pool, crew):
    # The old session is already stopped here: a refusal would leave the agent down.
    pool.host.cpu(67, 65)
    assert "reached compose" in crew("cycle")
    assert "reached compose" in crew("new", reuse_session=True)
    assert "reached compose" in crew("new", window_restore=True)


def test_tend_holds_a_respawn_and_names_the_host(pool, crew, monkeypatch, capsys):
    pool.host.cpu(67, 65)
    monkeypatch.setattr(cli, "_governors", lambda a: (config.load(pool.root), {}))
    cli.main(["--root", str(pool.root), "fleet", "tend", "-n"])
    said = capsys.readouterr()
    (row,) = [line for line in (said.out + said.err).splitlines()
              if "ian" in line and "host CPU high" in line][:1]
    assert "governed" in row
    pool.host.cpu(5, 5)
    cli.main(["--root", str(pool.root), "fleet", "tend", "-n"])
    said = capsys.readouterr()
    assert "host CPU high" not in said.out + said.err


def test_the_administrator_starts_on_a_busy_host(pool, crew):
    pool.host.cpu(67, 65)
    assert "reached compose" in crew("new", name="boss")


@pytest.mark.parametrize("argv", [("agent", "new", "ian"), ("fleet", "start", "ian"),
                                  ("attach", "ian"), ("agent", "spawn", "--ephemeral")])
def test_every_start_surface_takes_the_override(argv):
    assert cli._parse_args([*argv, "--despite-host", "incident"]).despite_host == "incident"


@pytest.mark.parametrize("squeeze", [lambda h: h.cpu(67, 65), lambda h: h.io(70, 65)])
def test_dispatch_to_a_stopped_agent_is_held_but_a_running_one_is_fed(pool, crew, monkeypatch,
                                                                      squeeze):
    (pool.root / "shantytown.toml").write_text(IO_TOML)
    squeeze(pool.host)
    a = SimpleNamespace(root=pool.root, registry="files", agent="ian")
    cfg = config.load(pool.root)
    monkeypatch.setattr(cli, "_governors", lambda a: (cfg, {"base": None}))
    monkeypatch.setattr(cli, "_governor_for", lambda *x: ("base", None, SimpleNamespace(
        alarm="", admits=lambda i, g: "", waives=lambda i, g: False)))
    from shantytown import work_class
    monkeypatch.setattr(work_class, "for_card", lambda v, *x: v)
    item = SimpleNamespace(id="it-1", labels=())
    assert "ian is stopped" in cli._dispatch_gate(a)(item, "ian")
    pool.panes.new_session("st-ian")
    assert cli._dispatch_gate(a)(item, "ian") == ""


# --- what an operator sees ----------------------------------------------------------------

def test_pool_status_and_the_governor_show_both_readings(pool, capsys):
    pool.host.cpu(67, 65)
    for args in (("agent", "spawn", "--pool", "status"), ("crew", "--governor")):
        cli.main(["--root", str(pool.root), *args])
        out = capsys.readouterr().out
        assert "cpu high pressure 67% 60s/65% 300s, holds at 40%, clears below 30%" in out
        assert "memory ok 50.0G available/floor 24G/62G" in out


# --- CPU weight ----------------------------------------------------------------------------

def test_a_job_scope_gets_the_configured_weight_and_crew_does_not(pool, monkeypatch, capsys):
    (pool.root / "shantytown.toml").write_text(
        TOML.replace("recruit = false", "recruit = false\ncpu_weight = 20"))
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    (rec,) = eph.live(pool.root)
    calls = []
    outcome = [panemem.Applied(True, "s.scope", "ok")]
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(panemem, "weigh_job", lambda pid, w: calls.append((pid, w)) or outcome[0])
    a, panes = SimpleNamespace(root=pool.root), SimpleNamespace(pane_pid=lambda s: "7")
    cli._weigh_job(a, Agent("ian"), panes, "st-ian")
    assert calls == []
    cli._weigh_job(a, Agent(rec["name"]), panes, "s")
    assert calls == [("7", 20)] and eph.read(pool.root, rec["name"])["cpu_weight"] == 20
    outcome[0] = panemem.Applied(False, None, "no scope")
    cli._weigh_job(a, Agent(rec["name"]), panes, "s")
    assert "CPUWeight=20 NOT applied: no scope" in capsys.readouterr().err


@pytest.mark.parametrize("shown, ok", [("20", True), ("100", False), ("", False)])
def test_the_weight_is_read_back(monkeypatch, shown, ok):
    monkeypatch.setattr(panemem, "resolve_pane_scope", lambda pid: ("s.scope", ""))
    ran = []

    def run(argv, **kw):
        ran.append(argv)
        return SimpleNamespace(returncode=0, stdout=shown + "\n", stderr="")
    monkeypatch.setattr(panemem.subprocess, "run", run)
    assert bool(panemem.weigh_job("7", 20)) is ok
    assert ran[0][-1] == "CPUWeight=20"


@pytest.mark.parametrize("bad", ["-1", "10001", "true"])
def test_config_refuses_a_bad_weight(tmp_path, bad):
    (tmp_path / "shantytown.toml").write_text(f"[ephemeral]\ncpu_weight = {bad}\n")
    with pytest.raises(config.ConfigError, match="cpu_weight"):
        config.load(tmp_path)


@pytest.mark.parametrize("bad", ["-1", "true", "1.5", '"500"'])
def test_config_refuses_a_bad_quota(tmp_path, bad):
    (tmp_path / "shantytown.toml").write_text(f"[ephemeral]\ncpu_quota_percent = {bad}\n")
    with pytest.raises(config.ConfigError, match="cpu_quota_percent"):
        config.load(tmp_path)


@pytest.mark.parametrize("setting", ["", "cpu_quota_percent = 0"])
def test_cpu_controls_off_make_no_call(pool, monkeypatch, setting):
    (pool.root / "shantytown.toml").write_text(f"[ephemeral]\n{setting}\n")
    assert config.load(pool.root).ephemeral.cpu_quota_percent == 0
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(panemem, "quota_job", lambda *args: pytest.fail("quota called"))
    monkeypatch.setattr(panemem, "weigh_job", lambda *args: pytest.fail("weight called"))
    card = Agent("eph-task-example-1")
    assert eph.is_ephemeral_name(card.name)
    cli._weigh_job(pool, card, SimpleNamespace(), "s")


@pytest.mark.parametrize("shown, ok", [
    ("5s", True), ("5000ms", True), ("5000000us", True),
    ("4s", False), ("infinity", False), ("", False), ("invalid", False),
])
def test_job_quota_without_weight(pool, monkeypatch, capsys, shown, ok):
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    (rec,) = eph.live(pool.root)
    (pool.root / "shantytown.toml").write_text("[ephemeral]\ncpu_quota_percent = 500\n")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=shown + "\n", stderr="")

    monkeypatch.setattr(panemem, "resolve_pane_scope", lambda pid: ("s.scope", ""))
    monkeypatch.setattr(panemem.subprocess, "run", run)
    panes = SimpleNamespace(pane_pid=lambda session: "7")
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    cli._weigh_job(pool, Agent(rec["name"]), panes, "s")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    cli._weigh_job(pool, Agent("worker"), panes, "s")
    assert not calls
    cli._weigh_job(pool, Agent(rec["name"]), panes, "s")
    assert calls == [
        ["systemctl", "--user", "set-property", "--runtime", "s.scope", "CPUQuota=500%"],
        ["systemctl", "--user", "show", "s.scope", "-p", "CPUQuotaPerSecUSec", "--value"],
    ]
    result = eph.read(pool.root, rec["name"])["cpu_quota_percent"]
    if ok:
        assert result == 500
    else:
        assert result.startswith("not applied:")
        assert "CPUQuota=500% NOT applied" in capsys.readouterr().err


def test_weight_failure_does_not_skip_quota(pool, monkeypatch):
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    (rec,) = eph.live(pool.root)
    (pool.root / "shantytown.toml").write_text(
        "[ephemeral]\ncpu_weight = 20\ncpu_quota_percent = 125\n")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(panemem, "resolve_pane_scope", lambda pid: ("s.scope", ""))

    def run(argv, **kwargs):
        return SimpleNamespace(returncode=int("CPUWeight=20" in argv), stdout="1s 250ms", stderr="failed")

    monkeypatch.setattr(panemem.subprocess, "run", run)
    cli._weigh_job(pool, Agent(rec["name"]), SimpleNamespace(pane_pid=lambda s: "7"), "s")
    job = eph.read(pool.root, rec["name"])
    assert "set-property failed" in job["cpu_weight"]
    assert job["cpu_quota_percent"] == 125
