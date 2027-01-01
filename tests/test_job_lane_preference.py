"""Which lane an unpinned job prefers when the fleet governs more lanes than jobs can use."""
import pytest

from shantytown import cli
from shantytown import ephemeral as eph
from shantytown import governor_balance as gb
from shantytown import recruit

from test_recruit import NOW, fill, policy, row, sprint_task


def job_balance(tmp_path, monkeypatch, usage, accounts=None, stale=()):
    """The verdict a job gets from a real fleet governor. usage: {lane: weekly pct or None}."""
    import time
    from types import SimpleNamespace
    from shantytown import fleet_governor as fg, governor as gov

    now = time.time()
    lanes = {}
    for name, pct in usage.items():
        at = now - 86400 if name in stale else now
        reading = {} if pct is None else {gov.SEVEN_DAY: gov.Reading(pct=pct, at=at, reset_at=now + 6 * 86400)}
        lanes[name] = gov.Governor(gov.Policy(), fg.FreshestReader({"here": reading}))
    cfg = SimpleNamespace(accounts=accounts or {})
    fleet = fg.FleetGovernor(fg.snapshot("here", lanes, [], hosts=["here"]), {}, tmp_path)
    monkeypatch.setattr(cli, "_governors", lambda a: (cfg, lanes))
    args = SimpleNamespace(_account_governor=fleet)
    return cli._spawn_balance(args, cfg), cli._fleet_balance(args)


def test_lane_no_job_can_use_does_not_hide_the_weekly_preference(tmp_path, monkeypatch):
    usage = {"agy": None, "base": 3, "codex": 23, "opencode": None}
    verdict, whole_fleet = job_balance(tmp_path, monkeypatch, usage)
    assert (verdict.verdict, verdict.prefer) == (gb.PREFER, "base")
    assert whole_fleet.verdict == gb.UNRATED
    pol = policy(max_agents=3)
    rows = [row(str(i)) for i in range(3)]
    out, _ = fill(tmp_path / "open", rows, pol=pol, balance=verdict)
    assert [t["harness"] for t in out.queued] == ["claude"] * 3
    # A preference never opens a lane the governor holds, or raises its cap.
    out, _ = fill(tmp_path / "held", rows, pol=pol, balance=verdict, admits=lambda h: h == "codex")
    assert [t["harness"] for t in out.queued] == ["codex"] * 3
    out, _ = fill(tmp_path / "capped", rows, balance=verdict,
                  pol=policy(max_agents=3, max_agents_by_harness={"claude": 1}))
    assert [t["harness"] for t in out.queued] == ["claude", "codex", "codex"]


@pytest.mark.parametrize("usage,stale,expected", [
    ({"agy": None, "base": 23, "codex": 3}, (), (gb.PREFER, "codex")),
    ({"agy": 0, "base": 20, "codex": 20}, (), (gb.BALANCED, None)),
    ({"agy": None, "base": 3, "codex": None}, (), (gb.UNRATED, None)),
    ({"agy": 10, "base": 3, "codex": 23}, ("codex",), (gb.REFRESH, None)),
    ({"agy": 1, "base": 3}, (), (gb.UNRATED, None)),
])
def test_job_lanes_still_need_two_fresh_readings(tmp_path, monkeypatch, usage, stale, expected):
    verdict, _ = job_balance(tmp_path, monkeypatch, usage, stale=stale)
    assert (verdict.verdict, verdict.prefer) == expected


def test_named_accounts_of_job_harnesses_stay_in_the_comparison(tmp_path, monkeypatch):
    from types import SimpleNamespace

    accounts = {name: SimpleNamespace(harness=harness, default=default) for name, harness, default in [
        ("main", "claude", True), ("spare", "claude", False),
        ("codex", "codex", True), ("other", "agy", True)]}
    usage = {"main": 3, "spare": 20, "codex": 23, "other": None}
    assert job_balance(tmp_path, monkeypatch, usage, accounts)[0].prefer == "claude"
    # The best account is not one an unpinned job may consume.
    assert job_balance(tmp_path, monkeypatch, {**usage, "main": 20, "spare": 3}, accounts)[0] is None
    assert job_balance(tmp_path, monkeypatch, {**usage, "spare": None}, accounts)[0].verdict == gb.UNRATED


def test_ranked_status_names_the_label_that_kept_ready_work_out(tmp_path):
    rows = [row("plain", issue_type="task"), row("urgent", issue_type="task", priority=0)]
    pol = policy(require_ready_label="sprint")
    out, _ = fill(tmp_path, rows, pol=pol)
    assert not out.queued and out.skipped == {"ineligible": 2}

    def ranked():
        return recruit.status_lines(tmp_path, pol, eph.pool_state(tmp_path), [], [], NOW)[-1]

    assert ranked().endswith('0 candidate(s) then; skipped ineligible 2; '
                             'only tasks labelled "sprint" can be recruited')
    fill(tmp_path, [sprint_task("a", labels=["repo:o/n", "sprint", "hold"])], pol=pol)
    assert ranked().endswith("skipped held 1")
