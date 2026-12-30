"""Exercise the quota-to-status path without a provider session."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import agy_usage, cli, config, governor

NOW = 1_800_000_000
GENERAL = "Gemini Models"
ARGON = "Gemini 4 Argon"


def response():
    def group(name, remaining):
        return {"name": name, "buckets": [
            {"window": "weekly", "remaining_fraction": remaining,
             "reset_time": "2027-01-15T09:00:00Z"}]}

    return {"status": "SUCCESS", "num_turns": 0, "command": {
        "name": "usage", "data": {"groups": [group(GENERAL, 1), group(ARGON, .75)]}}}


@pytest.mark.parametrize("group,expected", [(GENERAL, "0"), (ARGON, "25"), ("missing", "?")])
def test_weekly_status_without_admission_tiers(tmp_path, monkeypatch, capsys, group, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "shantytown.toml").write_text(f"""
[governor]
source = "stub"
stub_pct = 1
[[governor.tier]]
at = 90
action = "drain"

[governor.by_harness.agy]
max_agents = 2
source = "agy_usage"
limit_id = "{group}"
""")
    policy = config.load(tmp_path).governor.by_harness["agy"]
    assert policy.max_agents == 2 and not policy.active
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(response()))

    reader = agy_usage.AgyUsageReader
    monkeypatch.setattr(agy_usage, "AgyUsageReader",
                        lambda *a, now: reader(*a, now=lambda: NOW, run=run))
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    monkeypatch.setattr(cli, "_registry", lambda a: None)
    monkeypatch.setattr(cli, "_ready_count", lambda *a: None)
    monkeypatch.setattr(cli.creel_advisory_mod, "controller_line", lambda *a, **kw: "")
    assert cli._crew_governor(SimpleNamespace(root=tmp_path)) == 0
    line = next(s for s in capsys.readouterr().out.splitlines() if s.startswith("agy "))
    assert line.split()[:3] == ["agy", "ok", "?/?/?"]
    assert line.split()[3] == ("?/?/?" if expected == "?" else f"{expected}/-/3600")
    assert calls == [["agy", "-p", "/usage", "--output-format", "json"]]


@pytest.mark.parametrize("case", [
    "sign-in", "duplicate group", "duplicate bucket", "no weekly", "expired",
    "bad timestamp", "false turns", "unverified envelope", "bad fraction",
])
def test_unverified_weekly_usage_is_unknown(case):
    data = response()
    groups = data["command"]["data"]["groups"]
    buckets = groups[1]["buckets"]
    if case == "duplicate group":
        groups.append(groups[1])
    elif case == "duplicate bucket":
        buckets.append(buckets[0])
    elif case == "no weekly":
        buckets[0]["window"] = "5h"
    elif case == "expired":
        buckets[0]["reset_time"] = "2027-01-15T08:00:00Z"
    elif case == "bad timestamp":
        buckets[0]["reset_time"] = "invalid"
    elif case == "false turns":
        data["num_turns"] = False
    elif case == "unverified envelope":
        data = data["command"]["data"]
    elif case == "bad fraction":
        buckets[0]["remaining_fraction"] = 10**400

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, int(case == "sign-in"), json.dumps(data))

    reading = agy_usage.AgyUsageReader(governor.SEVEN_DAY, ARGON, run=run, now=lambda: NOW).read()
    assert not reading.ok and reading.pct is None


@pytest.mark.parametrize("case", [
    "base only", "wrong group", "unknown model", "wrong source", "stale",
    "future", "missing reset", "infinite reset", "boolean pct", "failed", "foreign reading", "short exhausted", "fresh",
])
def test_ephemeral_requires_own_group_without_inheriting_tiers(tmp_path, monkeypatch, case):
    from dataclasses import replace

    model = "gemini-4-argon-unknown" if case == "unknown model" else "gemini-4-argon-high"
    group = GENERAL if case == "wrong group" else ARGON
    source = "stub" if case == "wrong source" else "agy_usage"
    policy = f"""
[ephemeral.model_by_harness]
agy = "{model}"
[governor]
source = "agy_usage"
limit_id = "{ARGON}"
[[governor.tier]]
at = 10
action = "drain"
"""
    if case != "base only":
        policy += f"""
[governor.by_harness.agy]
source = "{source}"
limit_id = "{group}"
"""
    (tmp_path / "shantytown.toml").write_text(policy)
    monkeypatch.setattr(agy_usage.time, "time", lambda: NOW)
    weekly = governor.Reading(source="agy_usage", limit_id=ARGON, at=NOW,
                              reset_at=NOW + 600, pct=25)
    changes = {"stale": dict(at=NOW - 1000), "future": dict(at=NOW + 1),
               "missing reset": dict(reset_at=None), "failed": dict(ok=False),
               "infinite reset": dict(reset_at=float("inf")), "boolean pct": dict(pct=False),
               "foreign reading": dict(limit_id=GENERAL)}
    readings = {governor.SEVEN_DAY: replace(weekly, **changes.get(case, {}))}
    if case == "short exhausted":
        readings[governor.FIVE_HOUR] = replace(weekly, pct=100)
    calls = []

    def read_all(self):
        calls.append(self.limit_id)
        return readings

    monkeypatch.setattr(agy_usage.AgyUsageReader, "read_all", read_all)
    refusal = agy_usage.ephemeral_refusal(tmp_path, model)
    assert bool(refusal) == (case != "fresh")
    assert calls == ([] if case in ("base only", "wrong group", "unknown model", "wrong source")
                     else [ARGON])


@pytest.mark.parametrize("job", ["task", "review"])
def test_pool_checks_only_agy_and_cannot_borrow_general_quota(tmp_path, monkeypatch, job):
    (tmp_path / "shantytown.toml").write_text("""
[ephemeral.model_by_harness]
agy = "gemini-4-argon-high"
[governor.by_harness.agy]
source = "agy_usage"
limit_id = "Gemini 4 Argon"
""")
    data = response()
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(data))

    reader = agy_usage.AgyUsageReader
    monkeypatch.setattr(agy_usage.time, "time", lambda: NOW)
    monkeypatch.setattr(agy_usage, "AgyUsageReader", lambda *a, now: reader(*a, now=now, run=run))
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda *args: "")
    admits = cli._spawn_admits(SimpleNamespace(root=tmp_path), config.load(tmp_path), "admin", job)
    assert admits("codex") and not calls
    assert admits("agy")
    data["command"]["data"]["groups"][1]["buckets"][0]["remaining_fraction"] = 0
    assert not admits("agy")
    assert calls == [["agy", "-p", "/usage", "--output-format", "json"]] * 2
