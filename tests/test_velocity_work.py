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
    contexts = [dict(name=f"check-{i}", status="COMPLETED", conclusion="SUCCESS") for i in range(checks)]
    if pending:
        contexts.append(dict(status=pending, conclusion=None))
    rollup = dict(state="PENDING" if pending else "SUCCESS", contexts=connection(*contexts))
    return dict(number=n, headRefOid=head, isDraft=False, mergeable="MERGEABLE",
                updatedAt=cv._iso(NOW-1), mergeStateStatus="CLEAN", reviewDecision="APPROVED",
                baseRef=dict(branchProtectionRule=None),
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

    assert "work" not in sweep(tmp_path, provider)["repos"]["o/r"]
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
        if not t:
            assert "work" not in data["repos"]["o/r"]
            info.update(inventory(change(pending="IN_PROGRESS"), change(2, pending="IN_PROGRESS")))
            continue
        changes = data["repos"]["o/r"]["work"]["changes"]
        assert [c["state"] for c in changes] == ["running", "running"]
        assert all(c["since"] == NOW and c["usual_seconds"] == 900 for c in changes)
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
    row.update(labels=[dict(name="Pause")], draft=False)
    forges = vf.Forges({"forgejo": lambda: provider})
    source = vf.Source("git.example", "o/r", "forgejo")
    detail, _ = forges.repo_work(source, NOW, {}, {"o/r": ("hold", "pause")})
    assert detail["changes"][0]["state"] == "held"
    with pytest.raises(cv.Unknown):
        forges.repo_work(source, NOW, {}, {"o/other": ("hold", "pause")})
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


def test_expired_and_cleared_hold_with_raw_idle_unchanged(tmp_path, monkeypatch):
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
    monkeypatch.setattr(feed_hold.time, "time", lambda: NOW+2250)
    feed_hold.clear(tmp_path, "owen")
    assert lead(2300)["feed_held_until"] == lead(2400)["feed_held_until"] == NOW+2250
    feed_hold.hold(tmp_path, "owen", "operator", "closed:x", "pause", now=NOW+2500)
    assert lead(2600) is None
    (tmp_path / "feed-holds/owen.json").write_text("[]")
    assert lead(2700) is None


def test_stale_clock_never_makes_a_long_wait_look_short(tmp_path):
    provider = reader(inventory(change()))
    sweep(tmp_path, provider)
    sweep(tmp_path, provider, NOW+720)
    gap = sweep(tmp_path, provider, NOW+1620)
    assert "work" not in gap["repos"]["o/r"]
    assert gap["lead_work"] == {} and gap["idle_with_ready_seconds"]["owen"] == 1620
    current = sweep(tmp_path, provider, NOW+2340)
    assert current["lead_work"]["owen"]["items"][0]["since"] == NOW+1620
    assert current["repos"]["o/r"]["work"]["changes"][0]["since"] == NOW+1620


def test_failed_inventory_never_reuses_last_held_result(tmp_path):
    provider = reader(inventory(change(held=True)))
    assert sweep(tmp_path, provider)["repos"]["o/r"]["work"]["complete"]

    def failed(repo, *, timeout):
        raise TimeoutError

    provider.open_pulls = failed
    data = sweep(tmp_path, provider, NOW+720)
    assert data["complete"] and "work" not in data["repos"]["o/r"]


def test_request_delta_for_seventeen_repositories(tmp_path):
    repos = {f"o/r{i}": f"o/r{i}" for i in range(17)}
    rest = Forge(GH, 100)
    for repo in repos:
        rest.add(repo)
    calls = []

    def opened(repo, *, timeout):
        calls.append(repo)
        return inventory(*(change(i, held=True) for i in range(1, 9)))

    provider = vf.github(vf.Budget(), get=rest, open_pulls=opened)
    for work, count in [(None, 68), (provider.work, 85)]:
        rest.calls.clear()
        calls.clear()
        sources = _sources(repos=lambda: repos, repo_events=provider.repo_events, repo_work=work)
        path = tmp_path / "census.json"
        cv.tend_callback(tmp_path, path, sources, now=NOW)
        data = json.loads(path.read_text())
        assert data["complete"] and len(rest.calls) + len(calls) == count
        if work:
            assert sorted(calls) == sorted(repos)
            assert all(len(row["work"]["changes"]) == 8 for row in data["repos"].values())


@pytest.mark.parametrize("target", ["dangling", "empty", "real"])
def test_queue_directory_evidence_after_queued_work(tmp_path, target):
    provider = reader(inventory())
    queue = ephemeral.queue_dir(tmp_path)
    queue.mkdir(parents=True)
    ticket = queue / "q-000000000000.json"
    ticket.write_text(json.dumps(dict(state="queued", item="a")))
    for offset in (0, 720, 1440):
        data = sweep(tmp_path, provider, NOW+offset)
        assert data["lead_work"]["owen"]["items"] == [dict(state="queued")]

    if target == "real":
        ticket.unlink()
    else:
        queue.rename(tmp_path / "old-queue")
        destination = tmp_path / "target"
        if target == "empty":
            destination.mkdir()
        queue.symlink_to(destination, target_is_directory=True)

    data = sweep(tmp_path, provider, NOW+2160)
    assert data["complete"] and data["idle_with_ready_seconds"]["owen"] == 2160
    if target == "real":
        assert data["lead_work"]["owen"]["items"] == [dict(state="runnable", since=NOW+2160)]
    else:
        assert "lead_work" not in data


def test_symlink_ticket_cannot_suppress_idle(tmp_path):
    provider = reader(inventory())
    sweep(tmp_path, provider)
    queue = ephemeral.queue_dir(tmp_path)
    queue.mkdir(parents=True)
    stale = tmp_path / "old-ticket"
    stale.write_text(json.dumps(dict(state="queued", item="a")))
    (queue / "q-000000000000.json").symlink_to(stale)
    data = sweep(tmp_path, provider, NOW+720)
    assert data["complete"] and "lead_work" not in data
    assert data["idle_with_ready_seconds"]["owen"] == 720


@pytest.mark.parametrize("damage", ["missing", "partial", "future"])
def test_incomplete_clocks_reseed_without_suppressing_raw_alerts(tmp_path, damage):
    provider = reader(inventory(change(), change(2)))
    rows = [dict(id=k, assignee="owen") for k in ("a", "b")]

    def sample(offset):
        return sweep(tmp_path, provider, NOW+offset, ready_rows=lambda: rows)

    sample(0)
    sample(720)
    sample(1440)
    path = tmp_path / "velocity/work.json"
    old = json.loads(path.read_text())
    lead, repo = old["leads"]["owen"], old["repos"]["source"]
    if damage == "missing":
        del lead["starts"]
        repo.clear()
    else:
        for record in (lead, repo):
            starts = record["starts"]
            key = next(iter(starts))
            if damage == "partial":
                del starts[key]
            else:
                starts[key] = NOW+1441
    path.write_text(json.dumps(old))
    data = sample(2160)
    assert data["complete"] and data["idle_with_ready_seconds"]["owen"] == 2160
    assert "owen" not in data["lead_work"] and "work" not in data["repos"]["o/r"]
    recovered = sample(2880)
    assert {i["since"] for i in recovered["lead_work"]["owen"]["items"]} == {NOW+2160}
    assert {c["since"] for c in recovered["repos"]["o/r"]["work"]["changes"]} == {NOW+2160}


@pytest.mark.parametrize("problem", ["blocked", "missing", "skipped", "wrong_app", "no_rollup"])
def test_required_checks_must_be_proven_on_current_head(tmp_path, problem):
    row = change(checks=2)
    app = dict(id="ci")
    row["baseRef"]["branchProtectionRule"] = dict(
        requiredStatusChecks=[dict(context="check-0", app=app)])
    commit = row["commits"]["nodes"][0]["commit"]
    check = commit["statusCheckRollup"]["contexts"]["nodes"][0]
    check["checkSuite"] = dict(app=app)
    provider = reader(inventory(row))
    sweep(tmp_path, provider)
    assert sweep(tmp_path, provider, NOW+720)["repos"]["o/r"]["work"]["changes"][0]["state"] == "green"
    if problem == "blocked":
        row["mergeStateStatus"] = "BLOCKED"
    elif problem == "missing":
        check["name"] = "other"
    elif problem == "skipped":
        check["conclusion"] = "SKIPPED"
    elif problem == "wrong_app":
        check["checkSuite"] = dict(app=dict(id="other"))
    else:
        commit["statusCheckRollup"] = None
    data = sweep(tmp_path, provider, NOW+1440)
    assert data["complete"] and "work" not in data["repos"]["o/r"]


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("parent,members", [(None, ["a"]), (None, []), ("haul", ["a"])])
def test_bound_job_requires_parent_for_idle_evidence(tmp_path, live, parent, members):
    provider = reader(inventory())
    for offset in (0, 720, 1440):
        data = sweep(tmp_path, provider, NOW+offset)
        assert data["lead_work"]["owen"]["items"] == [dict(state="runnable", since=NOW)]

    job = dict(state="live" if live else "queued", kind="task" if members else "sweep",
               item=parent, bound_members=members)
    if not live:
        queue = ephemeral.queue_dir(tmp_path)
        queue.mkdir(parents=True)
        (queue / "q-000000000000.json").write_text(json.dumps(job))
    data = sweep(tmp_path, provider, NOW+2160, live=[job] if live else [])
    assert data["complete"] and data["idle_with_ready_seconds"]["owen"] == 2160
    if members and parent is None:
        assert "lead_work" not in data
    elif members:
        assert data["lead_work"]["owen"]["items"] == [dict(state="running" if live else "queued")]
    else:
        assert data["lead_work"]["owen"]["items"] == [dict(state="runnable", since=NOW)]


def forgejo_inventory(size, *, budget=None):
    rows = [dict(id=1000+i, number=i, head=dict(sha=A),
                 html_url=f"https://git.example/o/r/pulls/{i}", state="open",
                 labels=[dict(name="hold")] if i <= 50 else [], draft=i > 50,
                 updated_at=cv._iso(NOW-2)) for i in range(1, size+1)]
    pages = [(rows[:50], size), (rows[50:], size)]
    calls = []

    def api(path, *, counted, timeout):
        calls.append((path, counted, timeout))
        page = pages[len(calls)-1]
        if isinstance(page, Exception):
            raise page
        return page

    provider = vf.Forgejo("git.example", ("git.example",), api, budget or vf.Budget())
    provider._identity["o/r"] = dict(archived=False, allow_pull_requests=True)
    return provider, pages, calls


@pytest.mark.parametrize("size,requests", [(0, 1), (8, 1), (50, 1), (71, 2), (100, 2)])
def test_forgejo_counted_pages(size, requests):
    provider, _, calls = forgejo_inventory(size)
    detail, clocks = provider.work("o/r", NOW, {})
    assert detail["complete"] and clocks == {}
    assert detail["changes"] == [
        dict(number=i, state="held" if i <= 50 else "draft") for i in range(1, size+1)]
    assert calls == [(f"repos/o/r/pulls?state=open&page={i}&limit=50", True, 5)
                     for i in range(1, requests+1)]


@pytest.mark.parametrize("bad", [
    "duplicate", "duplicate_id", "short", "extra", "empty", "missing", "drift",
    "timeout", "ordinary", "repo", "future", "closed", "head",
])
def test_forgejo_partial_inventory_keeps_raw_rate(tmp_path, bad):
    provider, pages, calls = forgejo_inventory(71)
    rows, total = pages[1]
    if bad == "duplicate":
        rows[-1] = pages[0][0][0] | dict(id=1071)
    elif bad == "duplicate_id":
        rows[-1]["id"] = pages[0][0][0]["id"]
    elif bad == "short":
        rows.pop()
    elif bad == "extra":
        rows.append(rows[-1])
    elif bad == "empty":
        rows.clear()
    elif bad == "missing":
        pages[1] = rows, None
    elif bad == "drift":
        pages[1] = rows[:-1], total-1
    elif bad == "timeout":
        pages[1] = TimeoutError()
    else:
        rows[-1].update({
            "ordinary": dict(draft=False),
            "repo": dict(html_url="https://git.example/o/other/pulls/71"),
            "future": dict(updated_at=cv._iso(NOW+1)),
            "closed": dict(state="closed"),
            "head": dict(head=dict(sha="")),
        }[bad])
    data = sweep(tmp_path, provider)
    assert len(calls) == 2
    assert data["complete"] and "work" not in data["repos"]["o/r"]


@pytest.mark.parametrize("count", [None, True, -1, 101])
def test_forgejo_invalid_total_stops_before_second_read(count):
    provider, pages, calls = forgejo_inventory(71)
    pages[0] = pages[0][0], count
    with pytest.raises(cv.Unknown):
        provider.work("o/r", NOW, {})
    assert len(calls) == 1


def test_forgejo_second_page_shares_deadline():
    ticks = iter([0, 0, 4, 4, 6])
    provider, _, calls = forgejo_inventory(71, budget=vf.Budget(8, clock=lambda: next(ticks)))
    with pytest.raises(vf.BudgetSpent):
        provider.work("o/r", NOW, {})
    assert [timeout for _, _, timeout in calls] == [5, 2]
