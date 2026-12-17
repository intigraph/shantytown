"""The fleet halt (aegis-c3wr): enter at a usage threshold, silence the wake and
feed paths while in force, lift on a resume time, replenish or --clear."""
import json
from types import SimpleNamespace

import pytest

from shantytown import ephemeral, halt, stop_event, stop_policy


def _v(**windows):
    return SimpleNamespace(by_window=windows)


NOW = 1_800_000_000.0


def test_parse_off_by_default_and_defaults_resume_below():
    assert halt.parse({}) == halt.Policy()
    assert not halt.parse({}).auto
    assert halt.parse({"at": 95}) == halt.Policy(at=95.0, resume_below=85.0)
    assert halt.parse({"at": 95, "resume_below": 80}).resume_below == 80.0


@pytest.mark.parametrize("tbl", [
    {"at": 0}, {"at": 101}, {"at": True}, {"at": "95"},
    {"at": 90, "resume_below": 90},           # flaps every pass
    {"resume_below": 50},                     # replenish with no entry
    {"at": 95, "bogus": 1},
])
def test_parse_refuses_bad_tables(tbl):
    with pytest.raises(ValueError):
        halt.parse(tbl)


def test_config_reads_the_halt_table(tmp_path):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text("[halt]\nat = 95\nresume_below = 80\n")
    assert config.load(tmp_path).halt == halt.Policy(at=95.0, resume_below=80.0)


def test_enters_at_threshold_using_the_tightest_window(tmp_path):
    pol = halt.Policy(at=95.0, resume_below=80.0)
    rec, change = halt.evaluate(tmp_path, pol, {"claude": _v(five_hour=40.0, seven_day=96.0),
                                                "codex": _v(primary=10.0)}, now=NOW)
    assert rec is not None and rec["auto"] and "96%" in change
    assert halt.active(tmp_path, now=NOW + 1) is not None


def test_below_threshold_does_not_enter(tmp_path):
    rec, change = halt.evaluate(tmp_path, halt.Policy(at=95.0, resume_below=80.0),
                                {"claude": _v(seven_day=94.9)}, now=NOW)
    assert rec is None and change == "" and halt.read(tmp_path) is None


def test_blind_governor_neither_enters_nor_lifts(tmp_path):
    pol = halt.Policy(at=95.0, resume_below=80.0)
    assert halt.evaluate(tmp_path, pol, {"claude": _v()}, now=NOW) == (None, "")
    halt.set_halt(tmp_path, by="governor", reason="x", auto=True, resume_below=80.0, now=NOW)
    rec, change = halt.evaluate(tmp_path, pol, {"claude": _v()}, now=NOW + 60)
    assert rec is not None and change == ""


def test_lifts_on_replenish(tmp_path):
    pol = halt.Policy(at=95.0, resume_below=80.0)
    halt.evaluate(tmp_path, pol, {"c": _v(seven_day=97.0)}, now=NOW)
    rec, change = halt.evaluate(tmp_path, pol, {"c": _v(seven_day=85.0)}, now=NOW + 60)
    assert rec is not None, "85% is above resume_below; the halt must hold"
    rec, change = halt.evaluate(tmp_path, pol, {"c": _v(seven_day=12.0)}, now=NOW + 120)
    assert rec is None and "replenished" in change and halt.read(tmp_path) is None


def test_lifts_at_resume_time_and_hooks_see_it_before_tend(tmp_path):
    halt.set_halt(tmp_path, by="op", reason="night", until=NOW + 600, now=NOW)
    assert halt.active(tmp_path, now=NOW + 599) is not None
    assert halt.active(tmp_path, now=NOW + 600) is None   # no tend pass needed
    rec, change = halt.evaluate(tmp_path, halt.Policy(), {}, now=NOW + 601)
    assert rec is None and "resume time" in change and halt.read(tmp_path) is None


def test_manual_halt_without_lift_condition_holds_until_clear(tmp_path):
    halt.set_halt(tmp_path, by="op", reason="stop everything", now=NOW)
    rec, _ = halt.evaluate(tmp_path, halt.Policy(at=95.0, resume_below=80.0),
                           {"c": _v(seven_day=1.0)}, now=NOW + 86400)
    assert rec is not None
    assert halt.clear(tmp_path) and halt.active(tmp_path) is None


def test_dry_run_persists_nothing(tmp_path):
    rec, change = halt.evaluate(tmp_path, halt.Policy(at=50.0, resume_below=40.0),
                                {"c": _v(w=60.0)}, now=NOW, persist=False)
    assert rec is not None and "dry run" in change and halt.read(tmp_path) is None


def test_corrupt_record_reads_as_halted(tmp_path):
    halt.path(tmp_path).write_text("{not json")
    assert halt.active(tmp_path) is not None


def test_set_refuses_past_until_and_empty_reason(tmp_path):
    with pytest.raises(ValueError):
        halt.set_halt(tmp_path, by="op", reason="x", until=NOW - 1, now=NOW)
    with pytest.raises(ValueError):
        halt.set_halt(tmp_path, by="op", reason="  ", now=NOW)
    with pytest.raises(ValueError):
        halt.parse_until("2026-12-15T06:00:00")   # no timezone


def test_stop_policy_is_silent_while_halted(tmp_path, capsys):
    halt.set_halt(tmp_path, by="op", reason="halted")
    assert stop_policy.run(tmp_path, "sattler") == 0
    assert capsys.readouterr().out == ""   # no {"decision": "block"} wake


def test_stop_policy_still_runs_when_not_halted(tmp_path, monkeypatch):
    # The positive control: without a halt the policy reaches gather().
    reached = []

    def boom(*a, **k):
        reached.append(1)
        raise RuntimeError("gathered")
    monkeypatch.setattr(stop_policy, "gather", boom)
    assert stop_policy.run(tmp_path, "sattler", reg=SimpleNamespace(get=lambda n: None)) == 0
    assert reached


@pytest.mark.parametrize("mode", ["drain", "haul"])
def test_stop_event_drain_and_haul_are_silent_while_halted(tmp_path, monkeypatch, capsys, mode):
    monkeypatch.setenv("SHANTY_AGENT", "sattler")
    monkeypatch.setattr("shantytown.job_launch.local_job", lambda: None)
    halt.set_halt(tmp_path, by="op", reason="halted")
    assert stop_event._main([mode, "--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""


def test_pool_refuses_while_halted_and_never_persists_the_overlay(tmp_path):
    assert ephemeral.pool_refusal(ephemeral.pool_state(tmp_path)) == ""
    halt.set_halt(tmp_path, by="op", reason="tokens")
    pool = ephemeral.pool_state(tmp_path)
    assert "fleet halt" in ephemeral.pool_refusal(pool)
    with ephemeral.lock(tmp_path):
        ephemeral.set_pool(tmp_path, actor="op", now=NOW, size=2)
    assert "halted" not in json.loads(ephemeral.pool_path(tmp_path).read_text())
    halt.clear(tmp_path)
    assert ephemeral.pool_refusal(ephemeral.pool_state(tmp_path)) == ""


def test_cli_set_status_clear(tmp_path, monkeypatch, capsys):
    from shantytown import cli
    monkeypatch.setenv("SHANTY_AGENT", "sattler")
    base = dict(root=tmp_path, set=False, clear=False, status=False, until=None,
                resume_below=None, reason=None, dry_run=False)
    run = lambda *args: cli._cmd_halt(SimpleNamespace(**{**base, **dict(args)}))
    assert run() == 0
    assert run(("set", True)) != 0                        # needs a reason
    assert run(("set", True), ("reason", "r"), ("until", "2000-01-01T00:00:00Z")) != 0
    assert run(("set", True), ("reason", "tokens"), ("until", "2999-01-01T00:00:00Z"),
               ("resume_below", 80.0)) == 0
    assert run(("status", True)) == 1
    out = capsys.readouterr().out
    assert "FLEET HALTED" in out and "usage < 80%" in out and "2999-01-01" in out
    assert run(("clear", True)) == 0
    assert run(("status", True)) == 0
