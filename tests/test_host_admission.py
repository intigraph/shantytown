"""Host CPU and memory hold new work on every start path, and never lose it."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from shantytown import cli, config, host_admission, hostcpu, hostmem, panemem, recruit
from shantytown import ephemeral as eph
from shantytown.protocols import Agent
from test_ephemeral import NOW, _st, store  # noqa: F401

TOML = ("[ephemeral]\nmax_agents = 9\nunattended = false\nrequire_verified_identity = true\n"
        "recruit = false\n[hostcpu]\npressure_pct = 40\nclear_pct = 30\n"
        "[hostmem]\nfloor_gib = 24\n")
TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--item")


class Host:
    """The two kernel files, rewritten between admissions."""

    def __init__(self, tmp_path, monkeypatch):
        self.psi, self.mem = tmp_path / "psi", tmp_path / "meminfo"
        monkeypatch.setattr(hostcpu, "PRESSURE", self.psi)
        monkeypatch.setattr(hostmem, "MEMINFO", self.mem)
        monkeypatch.delenv("SHANTY_HOSTMEM_FLOOR_GIB", raising=False)
        self.cpu(2, 2)
        self.ram(50)

    def cpu(self, avg60, avg300):
        self.psi.write_text(f"some avg10=99.00 avg60={avg60:.2f} avg300={avg300:.2f} total=1\n"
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
    v = host_admission.read(config.load(tmp_path))
    assert not v.active and not v.refusal and v.lines() == [] and v.wire() == {}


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
    # It cannot queue and refuses overrides, and may be the fix for the pressure.
    pool.host.cpu(67, 65)
    seen = []

    def plan(req, **kw):
        seen.append((req.job, kw["pressure"]))
        raise eph.Refused("stop here")
    monkeypatch.setattr(eph, "plan", plan)
    from shantytown import job_apply
    monkeypatch.setattr(job_apply, "require_merged", lambda *a: None)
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


def test_dispatch_to_a_stopped_agent_is_held_but_a_running_one_is_fed(pool, crew, monkeypatch):
    pool.host.cpu(67, 65)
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
