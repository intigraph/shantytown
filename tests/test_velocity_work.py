"""Work evidence is optional. Unknown evidence must leave the raw alerts intact."""
import json
import subprocess

import pytest

from shantytown import crew_velocity as cv, ephemeral, feed_hold, velocity_forge as vf
from test_crew_velocity import _sources
from test_velocity_forge import A, B, GH, NOW, Forge, pull


def connection(*rows):
    return dict(totalCount=len(rows), nodes=list(rows))


def change(n=1, *, held=False, checks=1, pending=None, head=A):
    contexts = [dict(status="COMPLETED", conclusion="SUCCESS") for _ in range(checks)]
    if pending:
        contexts.append(dict(status=pending, conclusion=None))
    rollup = dict(state="PENDING" if pending else "SUCCESS", contexts=connection(*contexts))
    return dict(number=n, headRefOid=head, isDraft=False, mergeable="MERGEABLE",
                updatedAt=cv._iso(NOW-1), mergeStateStatus="CLEAN", reviewDecision="APPROVED",
                labels=connection(dict(name="hold")) if held else connection(),
                latestReviews=connection(dict(state="APPROVED", commit=dict(oid=head))),
                commits=dict(nodes=[dict(commit=dict(oid=head, statusCheckRollup=rollup))]))


def inventory(*rows):
    return dict(isArchived=False, isLocked=False, pullRequests=connection(*rows))


def reader(info, rest=None):
    return vf.github(vf.Budget(), get=rest, open_pulls=lambda repo, timeout: info)


def sweep(root, provider, stamp=NOW, **kwargs):
    path = root / "census.json"
    sources = _sources(live_jobs=kwargs.pop("live", []),
                       repo_work=lambda source, at, old: provider.work("o/r", at, old), **kwargs)
    cv.tend_callback(root, path, sources, now=stamp)
    return json.loads(path.read_text())


def test_held_inventory_and_request_delta(tmp_path):
    rows = [change(i, held=True, checks=4+i%2) for i in range(1, 9)]
    rows[0]["mergeable"] = "CONFLICTING"
    rest = Forge(GH, 100).add("o/r", *(pull(i) for i in range(1, 9)))
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        assert 0 < kw["timeout"] <= 5 and "graphql" in argv
        repo = dict(nameWithOwner="o/r", **inventory(*rows))
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(data=dict(repository=repo))))

    provider = vf.github(vf.Budget(), get=rest,
                         open_pulls=lambda repo, timeout: vf.gh_open(repo, timeout=timeout, run=run))
    base = provider.repo_events("o/r", NOW)
    assert len(rest.calls) == 12 and not calls
    rest.calls.clear()
    data = sweep(tmp_path, provider, repo_events=lambda _, stamp: provider.repo_events("o/r", stamp))
    row = data["repos"]["o/r"]
    work = row.pop("work")
    assert row == base and len(rest.calls) + len(calls) == 13
    assert work == dict(complete=True, frozen=False, timestamp=NOW,
                        changes=[dict(number=i, state="held") for i in range(1, 9)])


def test_continuous_green_restarts_on_hold_freeze_and_head_change(tmp_path):
    info = inventory(change())
    provider = reader(info)

    def work(offset):
        return sweep(tmp_path, provider, NOW+offset)["repos"]["o/r"]["work"]

    assert work(0)["changes"][0] == dict(number=1, state="green", since=NOW)
    assert work(721)["changes"][0]["since"] == NOW
    info.update(inventory(change(held=True)))
    assert work(800)["changes"][0]["state"] == "held"
    info.update(inventory(change()))
    assert work(900)["changes"][0]["since"] == NOW+900
    info["isLocked"] = True
    assert work(1000)["frozen"]
    info["isLocked"] = False
    assert work(1100)["changes"][0]["since"] == NOW+1100
    info.update(inventory(change(head=B)))
    assert work(1200)["changes"][0]["since"] == NOW+1200


def test_slow_ci_uses_one_history_read_for_all_heads(tmp_path):
    calls = []
    runs = [dict(id=i, html_url=f"https://github.com/o/r/actions/runs/{i}",
                 created_at=cv._iso(NOW-2000), updated_at=cv._iso(NOW-2000+duration),
                 conclusion="success") for i, duration in enumerate([100]*18+[900, 999], 1)]

    def rest(path, *, timeout):
        calls.append(path)
        return dict(total_count=20, workflow_runs=runs)

    info = inventory(change(pending="QUEUED"), change(2, pending="IN_PROGRESS"))
    provider = reader(info, rest)
    for t in (0, 720, 901):
        data = sweep(tmp_path, provider, NOW+t)
        changes = data["repos"]["o/r"]["work"]["changes"]
        assert [c["state"] for c in changes] == ["queued" if not t else "running", "running"]
        assert all(c["since"] == NOW and c["usual_seconds"] == 900 for c in changes)
        info.update(inventory(change(pending="IN_PROGRESS"), change(2, pending="IN_PROGRESS")))
    assert len(calls) == 3 and all("/actions/runs?" in p for p in calls)
    runs.pop()
    assert "work" not in sweep(tmp_path, provider, NOW+950)["repos"]["o/r"]


def test_exclusion_and_approval_precedence():
    assert vf._github_state(change() | dict(isDraft=True)) == "draft"
    assert vf._github_state(change() | dict(mergeable="CONFLICTING")) == "conflict"
    row = change()
    row["latestReviews"]["nodes"][0]["state"] = "CHANGES_REQUESTED"
    assert vf._github_state(row) == "changes_requested"
    row = change()
    commit = row["commits"]["nodes"][0]["commit"]
    commit["statusCheckRollup"]["contexts"]["nodes"][0]["conclusion"] = "FAILURE"
    assert vf._github_state(row) == "failed"
    commit["statusCheckRollup"] = None
    assert vf._github_state(row) == "approved"
    row["latestReviews"]["nodes"][0]["commit"]["oid"] = B
    with pytest.raises(cv.Unknown):
        vf._github_state(row)


@pytest.mark.parametrize("bad", [
    dict(isLocked=None), dict(pullRequests=dict(totalCount=51, nodes=[])),
    inventory(change(), change()), inventory(change() | dict(labels=None)),
    inventory(change() | dict(updatedAt=cv._iso(NOW+1))),
    inventory(change() | dict(headRefOid=B)), inventory(change(pending="QUEUED")),
    inventory(change() | dict(labels=dict(totalCount=2, nodes=[dict(name="hold")]))),
])
def test_unknown_work_retains_rate_and_other_leads(tmp_path, bad):
    data = sweep(tmp_path, reader(inventory() | bad))
    assert data["complete"] and "work" not in data["repos"]["o/r"]
    assert data["lead_work"]["owen"]["items"] == [dict(state="runnable", since=NOW)]


def test_forgejo_requires_count_and_definite_exclusion(tmp_path):
    row = dict(number=1, head=dict(sha=A), html_url="https://git.example/o/r/pulls/1",
               state="open", labels=[dict(name="hold")], updated_at=cv._iso(NOW-2))
    total = 1

    def api(path, *, counted, timeout):
        assert counted and path.endswith("/pulls?state=open&page=1&limit=50")
        return [row], total

    provider = vf.Forgejo("git.example", ("git.example",), api, vf.Budget())
    provider._identity["o/r"] = dict(archived=False, allow_pull_requests=True)
    assert sweep(tmp_path, provider)["repos"]["o/r"]["work"]["changes"][0]["state"] == "held"
    total = 2
    assert "work" not in sweep(tmp_path, provider)["repos"]["o/r"]
    total = 1
    row.update(labels=[], draft=False)
    assert "work" not in sweep(tmp_path, provider)["repos"]["o/r"]


def test_queued_live_person_handoff_and_deferred(tmp_path):
    queue = ephemeral.queue_dir(tmp_path)
    queue.mkdir(parents=True)
    ticket = queue / "q-000000000000.json"
    ticket.write_text(json.dumps(dict(state="queued", item="a", bound_members=["b"])))
    rows = [dict(assignee="owen", id=k, **extra) for k, extra in zip("abcdef", [
        {}, {}, {}, dict(blocker_kind="blocked:human"), dict(labels=["handoff"]),
        dict(defer_until=cv._iso(NOW+60))])]
    provider = reader(inventory())
    data = sweep(tmp_path, provider, ready_rows=lambda: rows, live=[dict(item="c")])
    assert data["lead_work"]["owen"]["items"] == [
        dict(state=s) for s in ("queued", "queued", "running", "person", "handed_off", "deferred")]
    ticket.write_text("{")
    data = sweep(tmp_path, provider, NOW+720)
    assert data["complete"] and "lead_work" not in data
    assert data["idle_with_ready_seconds"]["owen"] == 720


def test_expired_and_cleared_hold_with_raw_idle_unchanged(tmp_path):
    provider = reader(inventory())

    def lead(offset):
        data = sweep(tmp_path, provider, NOW+offset)
        assert data["idle_with_ready_seconds"]["owen"] == offset
        return data["lead_work"].get("owen")

    assert lead(0)["feed_held_until"] == 0
    feed_hold.hold(tmp_path, "owen", "operator", cv._iso(NOW+800), "pause", now=NOW+100)
    assert lead(720)["feed_held_until"] == NOW+800
    for offset in (900, 1500, 2001):
        detail = lead(offset)
        assert detail["feed_held_until"] == NOW+800
        assert detail["items"] == [dict(state="runnable", since=NOW+800)]
    feed_hold.hold(tmp_path, "owen", "operator", cv._iso(NOW+4000), "pause", now=NOW+2100)
    assert lead(2200)["feed_held_until"] == NOW+4000
    feed_hold.clear(tmp_path, "owen")
    assert lead(2300)["feed_held_until"] == lead(2400)["feed_held_until"] == NOW+2300
    feed_hold.hold(tmp_path, "owen", "operator", "closed:x", "pause", now=NOW+2500)
    assert lead(2600) is None
    (tmp_path / "feed-holds/owen.json").write_text("[]")
    assert lead(2700) is None
