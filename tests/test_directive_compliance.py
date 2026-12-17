"""Directive compliance: the administrator is prompted when a directive is not
being followed.

The motivating state, replayed below: "full speed ahead" and "fully utilize
claude and codex" were in force while one ephemeral job ran against 303 ready
items and 23 free slots. Nothing prompted anyone. Every check here is shown
saying no as well as yes, because a check that cannot fail proves nothing.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from shantytown import cli
from shantytown import config
from shantytown import directive_compliance as dc
from shantytown import stop_policy as sp
from shantytown.config import Fleet


FULL_SPEED = dc.Directive(key="full-speed-ahead", excerpt="full speed ahead",
                          check="utilization",
                          action="spawn ephemeral jobs toward the cap")


def _lane(live, cap=24, under=True, lost=False):
    return dc.Lane(harness="claude", live=live, cap=cap, under_pace=under,
                   pace="seven_day 43%used/60%elapsed", signal_lost=lost)


def _ready(n):
    return [{"id": f"x-{i}", "rank": i, "lane": "next",
             "labels": ["repo:o/r"]} for i in range(n)]


def _tonight(live=1):
    return dc.Facts(lanes=[_lane(live)], ready=303, ready_rows=_ready(303))


# --- utilization: tonight's state FAILS, a full fleet PASSES ----------------

def test_tonight_one_live_against_a_cap_of_24_with_303_ready_fails():
    (r,) = dc.evaluate([FULL_SPEED], _tonight(live=1))
    assert r.status == dc.FAIL
    assert "claude live 1/24" in r.evidence and "23 free slot(s)" in r.evidence
    assert "ready 303" in r.evidence
    line = r.line()
    assert line.startswith('DIRECTIVE NOT FOLLOWED: full-speed-ahead "full speed ahead"')
    assert "| evidence: " in line and "| do: spawn ephemeral jobs" in line


def test_twenty_live_is_compliant():
    (r,) = dc.evaluate([FULL_SPEED], _tonight(live=20))
    assert r.status == dc.PASS


def test_under_cap_but_over_pace_is_compliant():
    facts = dc.Facts(lanes=[_lane(1, under=False)], ready=303)
    assert dc.evaluate([FULL_SPEED], facts)[0].status == dc.PASS


def test_under_cap_with_no_ready_work_is_compliant():
    facts = dc.Facts(lanes=[_lane(1)], ready=0)
    assert dc.evaluate([FULL_SPEED], facts)[0].status == dc.PASS


def test_threshold_is_configurable():
    d = dc.Directive(key="k", check="utilization:min_live_ratio=0.9")
    assert dc.evaluate([d], _tonight(live=20))[0].status == dc.FAIL


@pytest.mark.parametrize("facts", [
    dc.Facts(lanes=None, ready=303),
    dc.Facts(lanes=[_lane(1, lost=True)], ready=303),
    dc.Facts(lanes=[_lane(1, under=None)], ready=303),
    dc.Facts(lanes=[_lane(1)], ready=None),
])
def test_unreadable_inputs_are_unknown_not_compliant(facts):
    assert dc.evaluate([FULL_SPEED], facts)[0].status == dc.UNKNOWN


def test_a_directive_with_no_predicate_is_unchecked():
    (r,) = dc.evaluate([dc.Directive(key="be-kind", excerpt="be kind")],
                       _tonight())
    assert r.status == dc.UNCHECKED


# --- the other built-ins ------------------------------------------------------

def test_backlog_ranked_fails_above_thresholds_and_passes_below():
    d = dc.Directive(key="ranked", check="backlog-ranked:max_unranked=2,max_no_repo=5")
    rows = _ready(10) + [{"id": "u1"}, {"id": "u2"}, {"id": "u3", "rank": 1}]
    (r,) = dc.evaluate([d], dc.Facts(ready_rows=rows))
    assert r.status == dc.FAIL and "3 unranked or unlaned" in r.evidence
    (r,) = dc.evaluate([d], dc.Facts(ready_rows=_ready(10)))
    assert r.status == dc.PASS
    (r,) = dc.evaluate([d], dc.Facts(ready_rows=None))
    assert r.status == dc.UNKNOWN


def test_idle_with_ready():
    d = dc.Directive(key="busy", check="idle-with-ready:idle_minutes=10")
    fail = dc.evaluate([d], dc.Facts(ready=5, idle_minutes={"lex": 30, "tim": 2}))[0]
    assert fail.status == dc.FAIL and "lex 30m" in fail.evidence
    assert "tim" not in fail.evidence and fail.fingerprint == "lex"
    assert dc.evaluate([d], dc.Facts(ready=0, idle_minutes={"lex": 30}))[0].status == dc.PASS
    assert dc.evaluate([d], dc.Facts(ready=5, idle_minutes={"lex": 3}))[0].status == dc.PASS
    assert dc.evaluate([d], dc.Facts(ready=5, idle_minutes=None))[0].status == dc.UNKNOWN


def test_hold_scope_gaming_may_hold_builds_only():
    d = dc.Directive(key="hold-scope", check="hold-scope")
    assert dc.evaluate([d], dc.Facts(launch_holds=("gaming",)))[0].status == dc.FAIL
    assert dc.evaluate([d], dc.Facts(launch_holds=()))[0].status == dc.PASS
    assert dc.evaluate([d], dc.Facts(launch_holds=("gaming", "manual")))[0].status == dc.PASS
    assert dc.evaluate([d], dc.Facts(launch_holds=None))[0].status == dc.UNKNOWN


def test_stored_query_predicate():
    d = dc.Directive(key="q", check="query:my_rule")
    rows = lambda root, name, params, limit: [{"x": 1}] if name == "my_rule" else []
    assert dc.evaluate([d], dc.Facts(), query=rows)[0].status == dc.FAIL
    assert dc.evaluate([d], dc.Facts(), query=lambda *a, **k: [])[0].status == dc.PASS

    def broken(*a, **k):
        raise OSError("http://secret.invalid refused")
    r = dc.evaluate([d], dc.Facts(), query=broken)[0]
    assert r.status == dc.UNKNOWN and "secret" not in r.evidence


# --- parsing --------------------------------------------------------------

def test_config_parses_directives_and_refuses_a_typo(tmp_path):
    cfg = tmp_path / "shanty.toml"
    good = ('[directives.full-speed]\nexcerpt = "full speed ahead"\n'
            'check = "utilization:min_live_ratio=0.7"\n[directives.kind]\n')
    assert dc.parse({"a": {"check": "utilization"}, "b": {}})[1].check is None
    with pytest.raises(ValueError):
        dc.parse({"a": {"check": "utilisation"}})
    with pytest.raises(ValueError):
        dc.parse({"a": {"check": "utilization:nope=1"}})
    with pytest.raises(ValueError):
        dc.parse({"a": {"chek": "utilization"}})
    data = __import__("tomllib").loads(good)
    found = config._directives(cfg, data["directives"])
    assert [d.key for d in found] == ["full-speed", "kind"]


def test_graph_directives_merge_with_config_bindings():
    listed = dc.from_rows([
        {"directive": "http://x/ontology/om-1", "label": "full-speed",
         "text": "full speed ahead"},
        {"directive": "http://x/ontology/om-2", "text": "be kind"}])
    merged = dc.merge([dc.Directive(key="full-speed", check="utilization")], listed)
    by = {d.key: d for d in merged}
    assert by["full-speed"].check == "utilization"
    assert by["full-speed"].excerpt == "full speed ahead"
    assert by["om-2"].check is None          # reported UNCHECKED, not dropped


# --- persistence ------------------------------------------------------------

def test_latest_round_trip_and_staleness(tmp_path):
    results = dc.evaluate([FULL_SPEED], _tonight())
    dc.record(tmp_path, results, now=1000.0)
    got, age = dc.latest(tmp_path, now=1060.0)
    assert [r.status for r in got] == [dc.FAIL] and age == 60.0
    (stale,), _ = dc.latest(tmp_path, now=1000.0 + dc.STALE_AFTER_S + 1)
    assert stale.status == dc.UNKNOWN and "tend" in stale.evidence


def test_never_evaluated_is_silent_only_when_nothing_is_declared(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_declared", lambda root: False)
    assert dc.latest(tmp_path) == ([], None)
    monkeypatch.setattr(dc, "_declared", lambda root: True)
    (r,), _ = dc.latest(tmp_path)
    assert r.status == dc.UNKNOWN


def test_idle_clock_starts_at_first_sighting_and_resets_when_busy(tmp_path):
    assert dc.idle_minutes(tmp_path, ["lex"], now=0) == {"lex": 0}
    assert dc.idle_minutes(tmp_path, ["lex"], now=600) == {"lex": 10}
    assert dc.idle_minutes(tmp_path, [], now=700) == {}
    assert dc.idle_minutes(tmp_path, ["lex"], now=800) == {"lex": 0}


# --- the Stop policy: rank 2b --------------------------------------------------

def _inp(results, last=None, **kw):
    return sp.Inputs(me="hammond", role="administrator", directives=results,
                     directive_last=last, **kw)


def test_stop_hook_blocks_on_tonights_state():
    results = dc.evaluate([FULL_SPEED], _tonight(live=1))
    v = sp.decide(_inp(results))
    assert v.block and v.by == sp.BY_DIRECTIVE
    assert "DIRECTIVE NOT FOLLOWED: full-speed-ahead" in v.reason
    assert sp.directive_ledger_update(_inp(results), v) == dc.state(results)


def test_stop_hook_is_silent_with_twenty_live():
    results = dc.evaluate([FULL_SPEED], _tonight(live=20))
    v = sp.decide(_inp(results))
    assert not v.block and v.by == sp.BY_NOTHING


def test_unchecked_alone_never_blocks():
    results = dc.evaluate([dc.Directive(key="kind")], _tonight())
    assert not sp.decide(_inp(results)).block


def test_blocks_once_per_changed_evidence():
    results = dc.evaluate([FULL_SPEED], _tonight(live=1))
    seen = dc.state(results)
    again = sp.decide(_inp(results, last=seen))
    assert not again.block and again.by == sp.BY_DIRECTIVE_UNCHANGED
    assert "full-speed-ahead" in again.reason
    assert sp.directive_ledger_update(_inp(results, last=seen), again) == seen
    # The ready count drifting is not new evidence ...
    drift = dc.evaluate([FULL_SPEED], dc.Facts(lanes=[_lane(1)], ready=290))
    assert not sp.decide(_inp(drift, last=seen)).block
    # ... a different live count is.
    moved = dc.evaluate([FULL_SPEED], _tonight(live=2))
    assert sp.decide(_inp(moved, last=seen)).block


def test_a_cleared_violation_clears_the_ledger_so_its_return_blocks():
    ok = dc.evaluate([FULL_SPEED], _tonight(live=20))
    inp = _inp(ok, last="something")
    assert sp.directive_ledger_update(inp, sp.decide(inp)) == ""


def test_unknown_blocks_once_too():
    results = dc.evaluate([FULL_SPEED], dc.Facts(lanes=None))
    v = sp.decide(_inp(results))
    assert v.block and "DIRECTIVE COMPLIANCE UNKNOWN" in v.reason


def test_stood_down_fleet_yields():
    results = dc.evaluate([FULL_SPEED], _tonight(live=1))
    v = sp.decide(_inp(results, fleet=Fleet(stood_down=True)))
    assert not v.block


def test_a_worker_is_never_blocked_by_directives():
    results = dc.evaluate([FULL_SPEED], _tonight(live=1))
    inp = sp.Inputs(me="lex", role="worker", directives=results)
    assert not sp.decide(inp).block


def test_the_tend_record_drives_the_stop_decision(tmp_path):
    """What tend records is what rank 2b reads back and blocks on."""
    dc.record(tmp_path, dc.evaluate([FULL_SPEED], _tonight()))
    results, _ = dc.latest(tmp_path)
    assert sp.decide(_inp(results)).block


# --- the tend sweep --------------------------------------------------------

class _Adapter:
    rows: list = []

    def __init__(self, root, reg):
        pass

    def ready(self):
        return SimpleNamespace(exact=lambda: list(self.rows))


def _lanes(live):
    window = SimpleNamespace(under=True, render=lambda: "seven_day 43%used/60%elapsed")
    return [{"lane": "claude", "live": live,
             "verdict": SimpleNamespace(max_agents=24, signal_lost=False),
             "utilization": SimpleNamespace(windows=[window])}]


@pytest.mark.parametrize("live,expect_block", [(1, True), (20, False)])
def test_one_tend_cycle_replays_tonight(tmp_path, monkeypatch, capsys, live, expect_block):
    from shantytown import feed_check
    _Adapter.rows = _ready(303)
    monkeypatch.setattr(feed_check, "TrackerAdapter", _Adapter)
    cfg = SimpleNamespace(directives=(FULL_SPEED, dc.Directive(key="be-kind")))
    a = SimpleNamespace(root=str(tmp_path), dry_run=False)
    cli._directive_compliance(a, None, None, None, cfg, _lanes(live))
    err = capsys.readouterr().err
    assert ("DIRECTIVE NOT FOLLOWED: full-speed-ahead" in err) is expect_block
    assert "UNCHECKED: be-kind" in err
    results, _ = dc.latest(tmp_path)
    assert sp.decide(_inp(results)).block is expect_block
    assert cli._tend_directives(a) == (cli.CANNOT_TELL if expect_block else cli.OK)
    view = capsys.readouterr().out
    assert "UNCHECKED" in view and ("FAIL" in view) is expect_block


def test_unreadable_board_is_unknown_in_tend(tmp_path, monkeypatch):
    from shantytown import feed_check

    class Broken(_Adapter):
        def ready(self):
            raise OSError("down")
    monkeypatch.setattr(feed_check, "TrackerAdapter", Broken)
    cfg = SimpleNamespace(directives=(FULL_SPEED,))
    a = SimpleNamespace(root=str(tmp_path), dry_run=True)
    cli._directive_compliance(a, None, None, None, cfg, _lanes(1))
    # A dry run evaluates but records nothing.
    assert not (tmp_path / "directive-compliance" / "latest.json").exists()


def test_ledger_round_trip(tmp_path):
    led = dc.Ledger(tmp_path)
    assert led.last("hammond") is None
    led.record("hammond", "x")
    assert led.last("hammond") == "x"
    assert json.loads((tmp_path / "directive-compliance" / "hammond.ledger.json")
                      .read_text()) == {"state": "x"}


def _example_directives_block() -> str:
    """The commented [directives.*] tables in the shipped example, uncommented."""
    import re
    example = (Path(__file__).resolve().parents[1] / "docs"
               / "shantytown.toml.example").read_text()
    start = example.index("# [directives.full-speed]")
    lines = []
    for line in example[start:].splitlines():
        if not line.startswith("# ") or not re.match(r"# (\[directives\.|\w+ = )", line):
            break
        lines.append(line[2:])
    return "\n".join(lines) + "\n"


def test_the_example_directives_parse(tmp_path):
    # An example that does not parse teaches operators a config st refuses.
    import tomllib
    block = _example_directives_block()
    got = dc.parse(tomllib.loads(block)["directives"])
    assert [d.key for d in got] == ["full-speed", "ranked-backlog"]
    assert all(d.check for d in got)


def test_the_example_check_would_catch_a_broken_example():
    import tomllib
    broken = _example_directives_block().replace("utilization:", "utilisation:")
    with pytest.raises(ValueError):
        dc.parse(tomllib.loads(broken)["directives"])
