"""Provider-bound velocity reads against two fake forges.

The two forges can hold the same owner/name with different contents, which is
the case the census got wrong: it asked GitHub about repositories hosted on
Forgejo. Every refusal here is paired with the read that succeeds.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from shantytown import cli, config
from shantytown import crew_velocity as cv
from shantytown import velocity_forge as vf

NOW = 1_800_000_000
HOUR = 3600
GH, FJ = "github.com", "git.example"
A, B = "a" * 40, "b" * 40


class Forge:
    """One forge host: repositories, their PRs and the pages it serves."""

    def __init__(self, host, page_cap):
        self.host, self.page_cap = host, page_cap
        self.repos, self.calls, self.override = {}, [], {}
        self.lock = threading.Lock()

    def add(self, repo, *pulls, issue_comments=()):
        self.repos[repo] = {"pulls": {p["number"]: p for p in pulls},
                            "issue_comments": list(issue_comments)}
        return self

    def __call__(self, path, *, timeout):
        with self.lock:
            self.calls.append(path)
        url = urlsplit(path)
        query = dict(parse_qsl(url.query))
        for pattern, answer in self.override.items():
            if re.search(pattern, path):
                if isinstance(answer, Exception):
                    raise answer
                return answer(path) if callable(answer) else answer
        _, owner, name, *tail = url.path.split("/")
        repo = f"{owner}/{name}"
        if repo not in self.repos:
            raise RuntimeError("404 SECRET-BODY")
        found = self._rows(repo, tail, query)
        if not isinstance(found, list) or "page" not in query:
            return found
        size = min(self.page_cap, int(query["per_page"]))
        start = (int(query["page"]) - 1) * size
        return found[start:start + size]

    def _rows(self, repo, tail, query):
        web = f"https://{self.host}/{repo}"
        word = "pull" if self.host == GH else "pulls"
        pulls = self.repos[repo]["pulls"]
        if not tail:
            return {"id": 1, "full_name": repo, "html_url": web}
        if tail == ["issues"]:
            assert (query.get("type") == "pulls") == (self.host != GH)
            rows = [{"id": 1000 + n, "number": n, "html_url": f"{web}/{word}/{n}",
                     "updated_at": cv._iso(p["updated"]),
                     "pull_request": {"merged_at": p["merged"] and cv._iso(p["merged"])}}
                    for n, p in pulls.items()]
            if self.host == GH:
                rows.append({"id": 9, "number": 9999, "html_url": f"{web}/issues/9999",
                             "updated_at": cv._iso(NOW)})
            return [r for r in rows if r["updated_at"] >= query["since"]]
        if tail == ["issues", "comments"]:
            rows = [(n, c) for n, p in pulls.items() for c in p["comments"]]
            out = [{"id": i, "created_at": cv._iso(t), "html_url": f"{web}/{word}/{n}#c{i}"}
                   for n, (i, t) in rows]
            return out + [{"id": i, "created_at": cv._iso(t), "html_url": f"{web}/issues/9999#c{i}"}
                          for i, t in self.repos[repo]["issue_comments"]]
        if tail == ["pulls", "comments"]:
            assert self.host == GH, "Forgejo has no repository-wide inline listing"
            return [{"id": i, "created_at": cv._iso(t), "html_url": f"{web}/pull/{n}#d{i}"}
                    for n, p in pulls.items() for r in p["reviews"] for i, t in r["inline"]]
        pull = pulls[int(tail[1])]
        if len(tail) == 2:
            return {"number": pull["number"], "html_url": f"{web}/{word}/{pull['number']}",
                    "merged": bool(pull["merged"]), "merge_commit_sha": pull["commit"],
                    "base": {"ref": pull["base"], "repo": {"full_name": repo}}}
        link = f"{web}/{word}/{pull['number']}"
        target = (f"https://api.github.com/repos/{repo}/pulls/{pull['number']}"
                  if self.host == GH else link)
        if len(tail) == 3:
            return [{"id": r["id"], "state": r["state"], "comments_count": len(r["inline"]),
                     "html_url": f"{link}#review-{r['id']}", "pull_request_url": target,
                     "submitted_at": cv._iso(r["at"])} for r in pull["reviews"]]
        assert self.host != GH
        review = next(r for r in pull["reviews"] if r["id"] == int(tail[3]))
        return [{"id": i, "created_at": cv._iso(t), "html_url": f"{link}/files#comment-{i}",
                 "pull_request_url": target, "pull_request_review_id": review["id"]}
                for i, t in review["inline"]]


def pull(number, *, merged=None, updated=None, commit=None, base="main", comments=(), reviews=()):
    return dict(number=number, merged=merged, updated=updated or merged or NOW, commit=commit,
                base=base, comments=comments, reviews=reviews)


def review(ident, at, *inline, state="COMMENTED"):
    return dict(id=ident, at=at, state=state, inline=inline)


@pytest.fixture
def world():
    gh, fj = Forge(GH, 100), Forge(FJ, 50)
    budget = vf.Budget()
    forges = vf.Forges({
        "github": lambda: vf.github(budget, get=gh),
        "forgejo": lambda: vf.Forgejo(FJ, (FJ, "git.alias"), fj, budget)})
    return SimpleNamespace(gh=gh, fj=fj, forges=forges)


def rows(world, *declared):
    inventory = world.forges.inventory(declared)
    return {name: world.forges.repo_events(source, NOW) for name, source in inventory.items()}


# ---------------------------------------------------------------- inventory

def test_mixed_inventory_reads_each_repository_from_its_own_host(world):
    world.gh.add("o/hub", pull(1, merged=NOW - 60)).add("o/quiet")
    world.fj.add("o/forge", pull(2, merged=NOW - 90), pull(3, merged=NOW - 120)).add("o/still")
    got = rows(world, f"{GH}/o/hub", f"{GH}/o/quiet", f"{FJ}/o/forge", f"{FJ}/o/still")
    assert {n: (r["host"], r["merges"], r["comments"]) for n, r in got.items()} == {
        "o/hub": (GH, [NOW - 60], []), "o/quiet": (GH, [], []),
        "o/forge": (FJ, [NOW - 90, NOW - 120], []), "o/still": (FJ, [], [])}
    assert not any("o/forge" in c or "o/still" in c for c in world.gh.calls)
    assert not any("o/hub" in c or "o/quiet" in c for c in world.fj.calls)


def test_same_name_on_both_forges_is_two_repositories(world):
    world.gh.add("o/r", pull(1, merged=NOW - 60))
    world.fj.add("o/r", pull(1, merged=NOW - 999), pull(2, merged=NOW - 998))
    got = rows(world, f"{GH}/o/r", f"{FJ}/o/r")
    assert {n: r["merges"] for n, r in got.items()} == {
        "github.com/o.r": [NOW - 60], "git.example/o.r": [NOW - 998, NOW - 999]}
    assert all(cv.NAME.fullmatch(name) for name in got)


def test_a_namesake_never_answers_for_a_missing_repository(world):
    world.gh.add("o/r", pull(1, merged=NOW - 60))
    with pytest.raises(cv.Unknown) as error:
        rows(world, f"{FJ}/o/r")
    assert world.gh.calls == [] and "SECRET" not in str(error.value)
    assert rows(world, f"{GH}/o/r")["o/r"]["merges"] == [NOW - 60]


@pytest.mark.parametrize("declared", [
    ("o/r",),                               # no source host
    ("elsewhere.example/o/r",),             # not a configured forge
    (f"{FJ}/o/r", "git.alias/o/r"),         # one repository under two host names
    (f"{FJ}/o/r", f"{FJ}/O/R"),
])
def test_unprovable_inventory_is_unknown(world, declared):
    with pytest.raises(cv.Unknown):
        world.forges.inventory(declared)
    assert world.gh.calls == world.fj.calls == []


def test_unavailable_forgejo_never_falls_back(world):
    def broken():
        raise RuntimeError("token SECRET")
    forges = vf.Forges({"github": lambda: vf.github(vf.Budget(), get=world.gh), "forgejo": broken})
    with pytest.raises(cv.Unknown) as error:
        forges.inventory([f"{FJ}/o/r"])
    assert "SECRET" not in str(error.value)
    assert set(forges.inventory([f"{GH}/o/r"])) == {"o/r"}


# ---------------------------------------------------------------- events

@pytest.mark.parametrize("side", ["gh", "fj"])
def test_every_comment_kind_counts_once_inside_six_hours(world, side):
    old = NOW - 7 * HOUR
    forge = getattr(world, side).add(
        "o/r",
        pull(1, comments=[(1, NOW - 10), (2, old)],
             reviews=[review(1, NOW - 20, (11, NOW - 30), (12, old)),
                      review(2, old, (13, NOW - 40)),         # a new reply on an old review
                      review(3, NOW - 5, state="PENDING")]),
        issue_comments=[(77, NOW - 1)])
    got = rows(world, f"{forge.host}/o/r")["o/r"]
    assert got["comments"] == [NOW - 10, NOW - 20, NOW - 30, NOW - 40]


def test_forgejo_review_requests_are_not_comments(world):
    world.fj.add("o/r", pull(1, reviews=[review(1, NOW - 5, state="REQUEST_REVIEW")]))
    assert rows(world, f"{FJ}/o/r")["o/r"]["comments"] == []


@pytest.mark.parametrize("side", ["gh", "fj"])
def test_long_listings_are_read_to_the_end(world, side):
    pulls = [pull(n, merged=NOW - n * 60, updated=NOW - 6 * HOUR - n * 60) for n in range(1, 251)]
    pulls[0] = pull(1, merged=NOW - 60, comments=[(n, NOW - n) for n in range(1, 221)])
    forge = getattr(world, side).add("o/r", *pulls)
    got = rows(world, f"{forge.host}/o/r")["o/r"]
    assert len(got["merges"]) == 250 and len(got["comments"]) == 220
    assert got["since"] <= NOW - cv.MERGE_COVERAGE_S


def test_forgejo_server_page_cap_below_the_request_does_not_truncate(world):
    world.fj.page_cap = 20
    world.fj.add("o/r", *[pull(n, merged=NOW - n) for n in range(1, 46)])
    assert len(rows(world, f"{FJ}/o/r")["o/r"]["merges"]) == 45


BAD_PAGE = [{"id": 1}]


@pytest.mark.parametrize("side", ["gh", "fj"])
@pytest.mark.parametrize("pattern,answer", [
    (r"/o/r$", RuntimeError("down")),
    (r"/o/r$", {"full_name": "o/renamed", "html_url": "https://x/o/renamed"}),
    (r"/o/r$", {"full_name": "o/r", "html_url": "https://elsewhere.example/o/r"}),
    (r"/issues\?", subprocess.TimeoutExpired("x", 1)),
    (r"/issues\?", {"message": "partial"}),
    (r"/issues\?", [{"number": 1}]),
    (r"/issues\?", [{"id": 1, "number": 1, "pull_request": {}}]),
    (r"/issues\?.*page=2", ValueError("truncated JSON")),
    (r"/issues/comments", BAD_PAGE),
    (r"/issues/comments", RuntimeError("429")),
    (r"/pulls/1/reviews\?", RuntimeError("500")),
    (r"/pulls/1/reviews\?", [{"id": 5, "state": "APPROVED", "comments_count": 0}]),
    (r"/pulls/(comments|1/reviews/2/comments)", RuntimeError("500")),
    (r"/pulls/(comments|1/reviews/2/comments)", {"message": "no"}),
])
def test_failed_or_partial_reads_are_unknown(world, side, pattern, answer):
    pulls = [pull(n, merged=NOW - n, updated=NOW - 6 * HOUR - n) for n in range(2, 102)]
    forge = getattr(world, side).add(
        "o/r", pull(1, reviews=[review(2, NOW - 5, (3, NOW - 5))]), *pulls)
    assert rows(world, f"{forge.host}/o/r")["o/r"]["comments"] == [NOW - 5, NOW - 5]
    forge.override = {pattern: answer}
    with pytest.raises(cv.Unknown):
        rows(world, f"{forge.host}/o/r")


def test_forgejo_short_inline_read_is_unknown(world):
    world.fj.add("o/r", pull(1, reviews=[review(2, NOW - 5, (3, NOW - 5), (4, NOW - 4))]))
    world.fj.override = {r"/reviews/2/comments": [{"id": 3, "created_at": cv._iso(NOW - 5)}]}
    with pytest.raises(cv.Unknown, match="incomplete"):
        rows(world, f"{FJ}/o/r")


def test_repeated_page_and_endless_listing_are_unknown(world, monkeypatch):
    world.fj.add("o/r", *[pull(n) for n in range(1, 60)])
    first = world.fj("repos/o/r/issues?type=pulls&since=0&per_page=50&page=1", timeout=1)
    world.fj.override = {r"/issues\?": lambda _path: first}
    with pytest.raises(cv.Unknown, match="repeated"):
        rows(world, f"{FJ}/o/r")
    world.fj.override = {}
    monkeypatch.setattr(vf, "MAX_PAGES", 2)
    with pytest.raises(cv.Unknown, match="exceeds"):
        rows(world, f"{FJ}/o/r")


# ---------------------------------------------------------------- merge proof

def test_proof_is_bound_to_the_recorded_forge(world):
    world.gh.add("o/r", pull(5, merged=NOW - 1, commit=A))
    world.fj.add("o/r", pull(5))
    prove = world.forges.merge_proof
    assert prove([("github", "o/r", 5)]) == cv.MergeProof(
        "merged", "github.com/o/r", A, whole_scope=True, proof=f"github.com/o/r#5@{A}")
    # The namesake merged; this one did not.
    assert prove([("forgejo", "o/r", 5)]).state == "none"
    mixed = prove([("github", "o/r", 5), ("forgejo", "o/r", 5)])
    assert mixed.state == "partial" and not mixed.whole_scope
    # Nothing says which forge: a merged namesake is no proof.
    assert prove([(None, "o/r", 5)]).state == "unknown"
    assert prove([]).state == "none"


def test_proof_lists_every_host_qualified_commit(world):
    world.gh.add("o/r", pull(5, merged=NOW, commit=A))
    world.fj.add("o/r", pull(7, merged=NOW, commit=B))
    got = world.forges.merge_proof([("github", "o/r", 5), ("forgejo", "o/r", 7)])
    assert got.whole_scope and got.proof == f"git.example/o/r#7@{B}, github.com/o/r#5@{A}"


@pytest.mark.parametrize("change", [
    {"merge_commit_sha": "abc"}, {"merge_commit_sha": None}, {"number": 6}, {"merged": None},
    {"base": {"ref": "main", "repo": {"full_name": "o/other"}}}, {"base": None},
    {"html_url": "https://elsewhere.example/o/r/pulls/5"},
])
@pytest.mark.parametrize("side,forge", [("gh", "github"), ("fj", "forgejo")])
def test_inexact_proof_is_unknown(world, side, forge, change):
    host = getattr(world, side).add("o/r", pull(5, merged=NOW, commit=A), pull(6, merged=NOW,
                                    commit=A, base="dev"))
    row = host("repos/o/r/pulls/5", timeout=1)
    host.override = {r"/pulls/5$": row}
    assert world.forges._commit((forge, "o/r", 5)) == A
    assert world.forges.merge_proof([(forge, "o/r", 6)]).state == "none"
    host.override = {r"/pulls/5$": row | change}
    assert world.forges.merge_proof([(forge, "o/r", 5)]).state == "unknown"


def test_job_links_keep_the_recorded_forge():
    def rec(item, pr, forge=None, repo="o/r"):
        return {"item": item, "repo": repo, "pr": pr, "forge": forge}
    records = [rec("a", 1), rec("a", 1, "forgejo"), rec("b", 2), rec("c", 3, repo="o/declared"),
               rec("d", 4, "github", "o/declared"), rec("e", 5, "github"), rec("f", 5, "forgejo"),
               rec("g", 5)]
    assert cli._velocity_links(records, {"o/declared": "forgejo"}) == {
        "a": {("forgejo", "o/r", 1), (None, "o/r", 1)}, "b": {(None, "o/r", 2)},
        "c": {("forgejo", "o/declared", 3)}, "d": {(None, "o/declared", 4)},
        "e": {("github", "o/r", 5)}, "f": {("forgejo", "o/r", 5)}, "g": {(None, "o/r", 5)}}


def test_jobs_without_a_pr_add_no_link():
    # One hot job with no `pr` key once crashed the pass before any census.
    valid = {"item": "a", "repo": "o/r", "pr": 5, "forge": "github"}
    records = [{"item": "a", "repo": "o/r"}, valid, {"item": "a", "repo": "o/r", "pr": None},
               {"item": "b", "repo": "o/r"}, {"item": "c", "repo": None, "pr": None}, {},
               {"repo": "o/r", "pr": 6}, {"item": None, "repo": "o/r", "pr": 6},
               {"item": "", "repo": "o/r", "pr": 6}, {"item": ["a"], "repo": "o/r", "pr": 6}]
    assert cli._velocity_links(records, {}) == {"a": {("github", "o/r", 5)}}


@pytest.mark.parametrize("damage", [
    {"pr": True}, {"pr": False}, {"pr": "5"}, {"pr": 5.0}, {"pr": 0}, {"pr": -5}, {"pr": [5]},
    {"pr": {"number": 5}}, {"repo": None}, {"repo": ""}, {"repo": ["o/r"]}, {"forge": ["github"]},
])
def test_a_damaged_link_cannot_be_dropped_from_the_proof(world, damage):
    world.gh.add("o/r", pull(1, merged=NOW, commit=B), pull(5, merged=NOW, commit=A))
    valid = {"item": "a", "repo": "o/r", "pr": 5, "forge": "github"}
    assert world.forges.merge_proof(cli._velocity_links([valid], {})["a"]).whole_scope
    # Beside a merged PR, and alone: neither may read as merged or as unlinked.
    for records in ([valid, valid | damage], [valid | damage]):
        links = cli._velocity_links(records, {})
        assert world.forges.merge_proof(links["a"]).state == "unknown"
    absent = {k: v for k, v in valid.items() if k != "repo"}
    assert world.forges.merge_proof(cli._velocity_links([absent], {})["a"]).state == "unknown"


# ---------------------------------------------------------------- transport and budget

def test_github_reads_are_pinned_to_the_host():
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw["timeout"]))
        return subprocess.CompletedProcess(argv, len(calls) - 1, "[]", "SECRET")
    assert vf.gh_get("repos/o/r", timeout=7, run=run) == []
    assert calls == [(["gh", "api", "--hostname", "github.com", "repos/o/r"], 7)]
    with pytest.raises(RuntimeError) as error:
        vf.gh_get("repos/o/r", timeout=7, run=run)
    assert "SECRET" not in str(error.value)


def test_forgejo_client_supplies_address_aliases_and_timeout(monkeypatch):
    import urllib.request
    from shantytown.pr_preflight import ForgejoAPI
    api = ForgejoAPI(FJ, environ={"SHANTY_FORGE_URL": f"http://{FJ}:3000", "SHANTY_FORGE_TOKEN": "t",
                                  "SHANTY_FORGE_HOST_ALIASES": "git.alias"})
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request.full_url, timeout))
            raise OSError("down")
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: Opener())
    provider = vf.forgejo(api, vf.Budget(5))
    assert provider.host == FJ and provider.hosts == {FJ, "git.alias"}
    with pytest.raises(cv.Unknown):
        provider.pages("o/r", "/pulls/1/reviews")
    url, timeout = seen[0]
    assert url == f"http://{FJ}:3000/api/v1/repos/o/r/pulls/1/reviews?limit=50&page=1"
    assert 0 < timeout <= 5


def test_reads_and_writer_fit_between_tend_interval_and_expiry():
    tend_interval, expiry, writer = 12 * 60, 15 * 60, 30
    assert tend_interval + vf.CENSUS_BUDGET_S + writer < expiry


def test_spent_budget_stops_reading(world):
    clock = [0.0]
    budget = vf.Budget(90, clock=lambda: clock[0])
    assert budget.timeout() == vf.REQUEST_TIMEOUT_S
    clock[0] = 80
    assert budget.timeout() == 10
    world.fj.add("o/r", pull(5, merged=NOW, commit=A))
    provider = vf.Forgejo(FJ, (FJ,), world.fj, budget)

    def slow(_path):
        clock[0] = 91
        raise TimeoutError
    world.fj.override = {r"/issues\?": slow}
    with pytest.raises(cv.BudgetSpent):
        provider.repo_events("o/r", NOW)
    before = len(world.fj.calls)
    # A late proof is the pass's failure, never "unknown" for that item.
    with pytest.raises(cv.BudgetSpent):
        vf.Forges({"forgejo": lambda: provider}).merge_proof([("forgejo", "o/r", 5)])
    assert len(world.fj.calls) == before


# ---------------------------------------------------------------- the whole pass

def _pass(tmp_path, monkeypatch, world, *, signal_lost=False, items=("w-1",),
          repos=(f"{GH}/o/r", f"{FJ}/o/r", f"{FJ}/o/quiet"), real_ledger=False):
    from shantytown import ephemeral as eph
    (tmp_path / "shantytown.toml").write_text(
        f'[velocity]\ncensus = "{tmp_path / "v.json"}"\n'
        f'repos = {json.dumps(list(repos))}\n')
    cfg = config.load(tmp_path)
    recs = [{"item": "w-1", "repo": "o/r", "pr": 5, "forge": "forgejo", "name": "eph-1"}]
    if not real_ledger:
        monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                            [r for r in recs if where is None or where(r)])
        monkeypatch.setattr(eph, "live", lambda root: [])
    monkeypatch.setattr(vf, "forges", lambda api, budget: world.forges)
    monkeypatch.setattr(cv.time, "time", lambda: NOW)
    row = {"id": "w-1", "revision": 3, "status": "open", "labels": [], "dependencies": [],
           "dependents": [], "comments": []}
    monkeypatch.setattr(cli, "_tracker",
                        lambda a, **k: SimpleNamespace(stranded_read=lambda i: row | {"id": i}))
    monkeypatch.setattr(cli, "_priority_snapshot",
                        lambda a, **kw: ([{"id": i, "priority": 1, "assignee": "lead-a"}
                                           for i in items], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {"base": 5})
    lead = SimpleNamespace(name="lead-a", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None, {"base": object()},
                       {"base": SimpleNamespace(max_agents=7, signal_lost=signal_lost)})
    ledger = tmp_path / "velocity" / "stale-ready.json"
    return (json.loads((tmp_path / "v.json").read_text()),
            json.loads(ledger.read_text()) if ledger.exists() else {})


def test_tend_pass_over_both_forges(tmp_path, monkeypatch, world):
    world.gh.add("o/r", pull(5, merged=NOW - 9, commit=A))
    world.fj.add("o/r", pull(5, comments=[(1, NOW - 3)])).add("o/quiet")
    census, ledger = _pass(tmp_path, monkeypatch, world)
    assert census["complete"] is True
    assert {n: (r["forge"], r["merges"], r["comments"]) for n, r in census["repos"].items()} == {
        "github.com/o.r": ("github", [NOW - 9], []),
        "git.example/o.r": ("forgejo", [], [NOW - 3]), "o/quiet": ("forgejo", [], [])}
    # Two slots remain under the governor ceiling after five persistent agents.
    assert all(lane["allowed"] <= 2 for lane in census["lanes"].values())
    # The item's Forgejo PR is open; the merged GitHub namesake proves nothing.
    assert census["merged_on_main"] == 0 and ledger == {}
    # Once the Forgejo PR merges, the proof names that host.
    world.fj.add("o/r", pull(5, merged=NOW - 2, commit=B)).add("o/quiet")
    world.forges._proofs.clear()
    _, ledger = _pass(tmp_path, monkeypatch, world)
    assert ledger["w-1"]["proof"] == f"git.example/o/r#5@{B}"


def test_one_unreadable_forge_or_blind_governor_makes_the_pass_partial(tmp_path, monkeypatch, world):
    world.gh.add("o/r")
    world.fj.add("o/r").add("o/quiet")
    assert _pass(tmp_path, monkeypatch, world)[0]["complete"] is True
    assert _pass(tmp_path, monkeypatch, world, signal_lost=True)[0]["complete"] is False
    world.fj.override = {r"o/quiet": RuntimeError("down")}
    census, _ = _pass(tmp_path, monkeypatch, world)
    assert census["complete"] is False and "repos" not in census
    assert "git.example/o/quiet" in census["why"]


def _ledger(root):
    """Real hot and archived records, as the tend pass finds them on disk."""
    from shantytown import ephemeral as eph, ephemeral_archive as arc
    (root / "ephemeral").mkdir()
    jobs = [
        ("hot", False, dict(item="w-hot", repo="o/hub0", pr=5, forge="github")),
        ("archived", True, dict(item="w-archived", repo="o/forge0", pr=7, forge="forgejo")),
        # A merged PR beside jobs that never had one, in both places.
        ("mixed", False, dict(item="w-mixed", repo="o/hub0", pr=5, forge="github")),
        ("mixedhot", False, dict(item="w-mixed", repo="o/hub0")),
        ("mixedarchived", True, dict(item="w-mixed", repo="o/hub0")),
        ("nonehot", False, dict(item="w-none", repo="o/hub0")),
        ("nonenull", False, dict(item="w-none", repo=None, pr=None)),
        ("nonearchived", True, dict(item="w-none", repo="o/hub0")),
        # A merged PR beside an archived link nobody can read.
        ("damaged", False, dict(item="w-damaged", repo="o/hub0", pr=5, forge="github")),
        ("damagedarchived", True, dict(item="w-damaged", repo="o/hub0", pr=True, forge="github")),
        ("legacy", True, dict(item="w-legacy", repo="o/hub0", pr=5)),
    ]
    for name, archived, link in jobs:
        rec = dict(name=f"eph-task-{name}", job="task", state=eph.DONE, ended_at=NOW - 60, **link)
        eph.write(root, rec)
        if archived:
            arc.move(root, rec)
    eph.write(root, dict(name="eph-task-live", job="task", state=eph.LIVE, harness="claude",
                         item="w-none", repo="o/hub0"))
    assert len(eph.records(root)) == 7 and len(arc.archived_records(root)) == 5
    return sorted({link["item"] for _, _, link in jobs})


def test_tend_pass_reads_hot_and_archived_jobs_for_nineteen_repositories(
        tmp_path, monkeypatch, world):
    hub = [f"o/hub{n}" for n in range(10)]
    forge = [f"o/forge{n}" for n in range(9)]
    for name in hub:
        world.gh.add(name)
    for name in forge:
        world.fj.add(name)
    world.gh.add("o/hub0", pull(5, merged=NOW - 9, commit=A))
    world.fj.add("o/forge0", pull(7, merged=NOW - 8, commit=B, comments=[(1, NOW - 3)]))
    repos = [f"{GH}/{n}" for n in hub] + [f"{FJ}/{n}" for n in forge]
    items = _ledger(tmp_path)

    def run():
        return _pass(tmp_path, monkeypatch, world, items=items, repos=repos, real_ledger=True)

    # One unreadable quiet repository: a partial census, never eighteen rows.
    world.fj.override = {r"o/forge8": RuntimeError("down")}
    census, ledger = run()
    assert census["complete"] is False and "repos" not in census and ledger == {}
    assert "git.example/o/forge8" in census["why"]

    world.fj.override = {}
    census, ledger = run()
    assert census["complete"] is True and len(census["repos"]) == 19
    active = {n: (r["merges"], r["comments"]) for n, r in census["repos"].items()
              if r["merges"] or r["comments"]}
    assert active == {"o/hub0": ([NOW - 9], []), "o/forge0": ([NOW - 8], [NOW - 3])}
    assert census["lanes"]["claude"]["live_eph"] == 1
    hub_proof, forge_proof = f"github.com/o/hub0#5@{A}", f"git.example/o/forge0#7@{B}"
    assert {i: (r["state"], r["why"], r.get("proof")) for i, r in ledger.items()} == {
        "w-hot": ("unverified", "scope acceptance UNKNOWN", hub_proof),
        "w-archived": ("unverified", "scope acceptance UNKNOWN", forge_proof),
        "w-mixed": ("unverified", "scope acceptance UNKNOWN", hub_proof),
        "w-damaged": ("unverified", "merge proof UNKNOWN", None),
        "w-legacy": ("unverified", "merge proof UNKNOWN", None)}
    assert census["merged_on_main"] == 0 and census["unverified"] == 5


def test_legacy_link_cannot_borrow_another_items_forge(world):
    world.gh.add("o/r", pull(5, merged=NOW, commit=A))
    records = [{"item": "legacy", "repo": "o/r", "pr": 5},
               {"item": "explicit", "repo": "o/r", "pr": 5, "forge": "github"}]
    links = cli._velocity_links(records, {})
    assert world.forges.merge_proof(links["explicit"]).whole_scope
    assert world.forges.merge_proof(links["legacy"]).state == "unknown"
    conflict = cli._velocity_links(records, {"o/r": "forgejo"})
    assert world.forges.merge_proof(conflict["explicit"]).state == "unknown"


@pytest.mark.parametrize("side,inline", [("gh", False), ("fj", False), ("fj", True)])
@pytest.mark.parametrize("field,url", [
    ("html_url", None),
    ("html_url", "https://elsewhere.example/o/r/{word}/1"),
    ("html_url", "https://{host}/other/o/r/{word}/1"),
    ("html_url", "https://{host}/o/r/{word}/11"),
    ("pull_request_url", "https://{api}/o/r/pulls/11"),
])
def test_foreign_review_or_inline_is_unknown(world, side, inline, field, url):
    forge = getattr(world, side).add("o/r", pull(1, reviews=[review(2, NOW - 5, (3, NOW - 5))]))
    entry = f"{forge.host}/o/r"
    assert len(rows(world, entry)["o/r"]["comments"]) == 2
    path = "repos/o/r/pulls/1/reviews" + ("/2/comments" if inline else "")
    batch = forge(path, timeout=1)
    batch[0][field] = url and url.format(host=forge.host, word="pull" if side == "gh" else "pulls",
                                         api="api.github.com/repos" if side == "gh" else FJ)
    forge.override = {path + (r"$" if inline else r"\?[^&]+&page=1$"): batch}
    with pytest.raises(cv.Unknown, match="repository|mismatch"):
        rows(world, entry)


def test_late_success_cannot_prove_merge(world):
    now = [0]
    budget = vf.Budget(clock=lambda: now[0])
    now[0] = 89
    world.gh.add("o/r", pull(5, merged=NOW, commit=A))

    def late(path, *, timeout):
        assert timeout == 1
        now[0] = 100
        return world.gh(path, timeout=timeout)

    with pytest.raises(cv.BudgetSpent):
        vf.github(budget, get=late).merged_commit("o/r", 5)


# ---------------------------------------------------------------- remembered merges

DAY = 86400


@pytest.fixture
def later(world, tmp_path):
    """later(at) is a new pass at that time: only the file carries over."""
    def start(at=NOW, **factories):
        budget = vf.Budget()
        forges = vf.Forges({
            "github": lambda: vf.github(budget, get=world.gh),
            "forgejo": lambda: vf.Forgejo(FJ, (FJ,), world.fj, budget)} | factories)
        forges.remember(vf.MergeStore(tmp_path / "velocity" / "merged-prs.json", now=at))
        world.gh.calls.clear()
        world.fj.calls.clear()
        return forges
    start.path = tmp_path / "velocity" / "merged-prs.json"
    return start


def test_only_proven_merges_are_remembered(world, later):
    world.gh.add("o/r", pull(1, merged=NOW, commit=A), pull(2), pull(3, merged=NOW, commit=B,
                 base="dev"), pull(4, merged=NOW, commit="short"))
    world.fj.add("o/r", pull(1, merged=NOW, commit=B))
    links = [("github", "o/r", n) for n in (1, 2, 3, 4)] + [("forgejo", "o/r", 1)]

    def states(forges):
        forges.prefetch(links)
        return [forges.merge_proof([link]) for link in links]
    first = states(later())
    assert len(world.gh.calls + world.fj.calls) == 5
    assert later.path.stat().st_mode & 0o777 == 0o600
    assert states(later(NOW + 720)) == first
    assert [p.state for p in first] == ["merged", "none", "none", "unknown", "merged"]
    # The open, off-main and unprovable PRs are read again; the merges are not.
    assert sorted(world.gh.calls) == [f"repos/o/r/pulls/{n}" for n in (2, 3, 4)]
    assert world.fj.calls == []
    # An open PR that merges is seen on the next pass.
    world.gh.repos["o/r"]["pulls"][2].update(merged=NOW, commit=B)
    assert later(NOW + 1440).merge_proof([links[1]]).ref == B


def test_a_remembered_merge_answers_for_one_forge_host_repo_and_number(world, later):
    world.gh.add("o/r", pull(5, merged=NOW, commit=A), pull(6)).add("o/other", pull(5))
    world.fj.add("o/r", pull(5))
    assert later().merge_proof([("github", "o/r", 5)]).ref == A
    for link in [("forgejo", "o/r", 5), ("github", "o/other", 5), ("github", "o/r", 6)]:
        assert later().merge_proof([link]).state == "none"
    assert later().merge_proof([(None, "o/r", 5)]).state == "unknown"
    # The deployment's Forgejo moved: the old host's merge is no proof there.
    world.fj.add("o/r", pull(5, merged=NOW, commit=B))
    assert later().merge_proof([("forgejo", "o/r", 5)]).ref == B
    moved = Forge("new.example", 50).add("o/r", pull(5))
    forges = later(forgejo=lambda: vf.Forgejo("new.example", ("new.example",), moved, vf.Budget()))
    assert forges.merge_proof([("forgejo", "o/r", 5)]).state == "none"
    # Without its provider, a remembered merge is as unknown as a read.
    assert later(forgejo=lambda: 1 / 0).merge_proof([("forgejo", "o/r", 5)]).state == "unknown"


def test_remembered_merges_expire_between_seven_and_thirteen_days(world, later):
    links = [("github", "o/r", n) for n in range(1, 61)]
    world.gh.add("o/r", *(pull(n, merged=NOW, commit=A) for _, _, n in links))

    def reads(at):
        saved = later.path.read_text()
        later(at).prefetch(links)
        later.path.write_text(saved)
        return len(world.gh.calls)
    later().prefetch(links)
    assert reads(NOW + 7 * DAY - 1) == 0
    assert 0 < reads(NOW + 10 * DAY) < 60  # spread, not all in one pass
    assert reads(NOW + 13 * DAY + 1) == 60
    assert reads(NOW - 1) == 60  # recorded in the future
    # Expired evidence proves nothing when the fresh read fails.
    world.gh.override = {r"/pulls/": RuntimeError("down")}
    assert later(NOW + 14 * DAY).merge_proof(links[:1]).state == "unknown"


def test_a_damaged_file_costs_reads_and_never_a_proof(world, later):
    link = ("github", "o/r", 5)
    world.gh.add("o/r", pull(5, merged=NOW, commit=A))
    later().prefetch([link])
    good = json.loads(later.path.read_text())
    (key, entry), = good["merges"].items()
    later().prefetch([link])
    assert world.gh.calls == []
    # The PR now reads as open, so any proof below would come from the damage.
    world.gh.add("o/r", pull(5))
    bad_entries = [None, [], {}, entry | {"commit": "abc"}, entry | {"commit": None},
                   entry | {"read_at": None}, entry | {"read_at": True}, entry | {"read_at": "1"}]
    damage = [b"", b"{", b"\xff\xfe", b"[]", b"null", json.dumps(good)[:-9].encode()] + [
        json.dumps(d).encode() for d in
        [good | {"schema": "other"}, good | {"merges": [key]}, {"merges": good["merges"]}]
        + [good | {"merges": {key: row}} for row in bad_entries]]
    for raw in damage:
        later.path.write_bytes(raw)
        assert later().merge_proof([link]).state == "none", raw
        assert len(world.gh.calls) == 1
    # The next proven merge replaces the damaged file.
    later.path.write_bytes(b"{")
    world.gh.add("o/r", pull(5, merged=NOW, commit=A))
    later().prefetch([link])
    assert json.loads(later.path.read_text()) == good


def test_an_unwritable_store_does_not_fail_the_proof(world, later, monkeypatch, capsys):
    world.gh.add("o/r", pull(5, merged=NOW, commit=A))

    def full(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(vf, "write_private_json", full)
    assert later().merge_proof([("github", "o/r", 5)]).ref == A
    assert "not remembered (OSError)" in capsys.readouterr().err


def test_a_pass_out_of_time_keeps_the_merges_it_read(world, later):
    clock, budget_s = [0.0], 90
    links = [("github", "o/r", n) for n in range(1, 41)]
    world.gh.add("o/r", *(pull(n, merged=NOW, commit=A) for _, _, n in links))

    def slow(path, *, timeout):
        row = world.gh(path, timeout=timeout)
        if len(world.gh.calls) > 20:
            clock[0] = budget_s + 1
        return row
    budget = vf.Budget(budget_s, clock=lambda: clock[0])
    forges = later(github=lambda: vf.github(budget, get=slow))
    with pytest.raises(cv.BudgetSpent):
        forges.prefetch(links)
    kept = len(json.loads(later.path.read_text())["merges"])
    assert 0 < kept < 40
    # A remembered merge is no way around a spent budget either.
    with pytest.raises(cv.BudgetSpent):
        forges.merge_proof(links)
    later().prefetch(links)
    assert len(world.gh.calls) == 40 - kept


def test_a_repeated_pass_reads_fewer_prs_and_classifies_the_same(tmp_path, monkeypatch, world):
    world.gh.add("o/hub0", pull(5, merged=NOW - 9, commit=A))
    world.fj.add("o/forge0", pull(7, merged=NOW - 8, commit=B))
    items = _ledger(tmp_path)

    def run():
        world.forges._proofs.clear()
        world.gh.calls.clear()
        world.fj.calls.clear()
        out = _pass(tmp_path, monkeypatch, world, items=items, real_ledger=True,
                    repos=[f"{GH}/o/hub0", f"{FJ}/o/forge0"])
        calls = world.gh.calls + world.fj.calls
        return out, [c for c in calls if re.search(r"/pulls/\d+$", c)], len(calls)
    first, linked, total = run()
    assert first[0]["complete"] is True and len(linked) == 2
    second, linked, repeated = run()
    assert second == first and linked == [] and repeated == total - 2
