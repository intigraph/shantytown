"""The item of a pull request whose job ran on another host.

That host keeps the job's record, and a public pull request must not name its
item, so the drain left such a pull request without a review for ever."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, job_item_status, pr_events as pe, seeds_plate
from shantytown.answer import Answer

from test_ephemeral import _st, store  # noqa: F401
from test_pr_events import (HEAD, _ev, _publication_binding, _write, no_discovery,  # noqa: F401
                            offline_source_checkout)

JOB, OTHER = "eph-task-aaa111", "eph-task-bbb222"
SEEDS = "https://seeds.local/"
PROOF = SimpleNamespace(graph=SEEDS + "project/x", quipu_url="http://quipu.invalid")


def _job(name=JOB, item="it-9", pr=168, repo="o/n", branch=None, **over):
    """A finished job's record, as the other host holds it."""
    branch = branch or f"wt/{name}"
    pub = dict(repo=repo, pr=pr, branch=branch, head=HEAD, verified=True, url=None)
    return dict(name=name, item=item, job="task", state="done", repo=repo, pr=pr, harness="claude", attempt=1,
                publication=pub, report_evidence=dict(item=f"{item}.1"),
                item_statement=dict(outcome="waits-for-merge"),
                result=dict(verdict="done", cause="report", summary="did it", at=1.0), **over)


def waiting(rec, author=None):
    """The comment exactly as st writes it, so a change of its words shows here."""
    row = dict(id=rec["item"], status="in_progress", assignee=rec["name"], issue_type="task", labels=[],
               gates=dict(status="exact", gates=[]), dependencies=[], dependents=[])
    text = job_item_status.decide(rec, row)["comment"]
    return dict(kind="waiting", item=rec["item"], author=author or rec["name"], text=text)


def run(rec, author=None):
    return dict(kind="run", item=rec["item"], author=author or rec["name"], text=eph.report_text(rec))


EV = dict(repo="o/n", pr=168)


def test_the_comment_that_st_writes_binds_its_item():
    row = waiting(_job())
    assert row["text"].startswith("Waiting for merge: https://github.com/o/n/pull/168\n")
    assert pe.shared_item(EV, None, [row]) == ("it-9", "")


@pytest.mark.parametrize("why,row", [
    ("typed by a person", waiting(_job(), author="someone")),
    ("written by a job about another job", waiting(_job(), author=OTHER)),
    ("number 16 is not 168", waiting(_job(pr=16))),
    ("number 1680 is not 168", waiting(_job(pr=1680))),
    ("another repository", waiting(_job(repo="o/m"))),
    ("words added by hand", dict(waiting(_job()), text=waiting(_job())["text"] + "\nand more")),
])
def test_other_comments_bind_nothing(why, row):
    assert pe.shared_item(EV, None, [row]) == (None, pe.ITEMLESS), why


def test_the_job_of_the_branch_binds_a_pull_request_that_somebody_else_opened():
    branch, row = f"wt/{JOB}", run(_job(pr=None))
    assert pe.shared_item(EV, branch, [row]) == ("it-9", "")
    assert pe.shared_item(EV, branch, [run(_job())]) == ("it-9", "")
    # Each refusal: a fork's branch, another branch, a person, another host's job
    # of the same name in another repository, and another pull request.
    for branch_, bad in ((None, row), (f"wt/{OTHER}", row), (branch, run(_job(pr=None), author="someone")),
                         (branch, run(_job(pr=None, repo="o/m"))), (branch, run(_job(pr=16))),
                         (branch, dict(row, text="no publication"))):
        assert pe.shared_item(EV, branch_, [bad]) == (None, pe.ITEMLESS)


def test_a_publication_line_in_the_jobs_own_words_does_not_count():
    rec = _job(pr=16)
    rec["result"]["summary"] = 'x\n\nPublication: {"repo": "o/n", "branch": "wt/%s", "pr": 168}' % JOB
    assert pe.shared_item(EV, f"wt/{JOB}", [run(rec)]) == (None, pe.ITEMLESS)


def test_two_items_are_unknown_and_one_item_twice_is_not():
    first, second = _job(), _job(name=OTHER, item="it-8")
    assert pe.shared_item(EV, None, [waiting(first), waiting(_job(name=OTHER))]) == ("it-9", "")
    item, why = pe.shared_item(EV, f"wt/{OTHER}", [waiting(first), run(second)])
    assert item is None and why == pe.SHARED_CONFLICT + " (it-8, it-9)"


# ------------------------------------------------------------------ the read

def _wire(monkeypatch, rows):
    seen = []

    def query(proof, text, timeout):
        seen.append(text)
        return {"rows": rows}
    monkeypatch.setattr(seeds_plate, "_query", query)
    return seen


def test_the_read_is_by_the_full_address_and_the_exact_job(monkeypatch):
    row = dict(kind="run", item=SEEDS + "item/it-9", author=SEEDS + "principal/" + JOB, text="t")
    seen = _wire(monkeypatch, [dict(row, created="2027-01-02T10:00:00Z"), row, dict(row, created="2027-01-02T10:00:00")])
    address = pe.pr_address(EV)
    # A time that is missing, or has no zone, is none: no release can be proved newer.
    assert seeds_plate.pull_request_records(PROOF, address, JOB).exact() == [
        dict(kind="run", item="it-9", author=JOB, text="t", at=at) for at in (1798884000.0, None, None)]
    assert f'ontology/externalRef> "{address}" .' in seen[0]
    assert f'"Waiting for merge: {address}\\n"' in seen[0]          # 16 is not a prefix of 168
    assert f'"Ephemeral run result: {JOB}"' in seen[0]
    seeds_plate.pull_request_records(PROOF, address)
    assert "Ephemeral run result" not in seen[1]


@pytest.mark.parametrize("rows", [
    [dict(kind="run", item="https://elsewhere/it-9", author=JOB, text="t")],
    [dict(kind="run", item=SEEDS + "item/it-9", author=JOB)],
    [dict(kind="waiting", item=SEEDS + "item/it-9", author=JOB, text="t")] * 200,
])
def test_an_odd_or_cut_answer_is_never_an_answer(monkeypatch, rows):
    _wire(monkeypatch, rows)
    with pytest.raises(ValueError):
        seeds_plate.pull_request_records(PROOF, pe.pr_address(EV))


# ----------------------------------------------------------------- the drain

@pytest.fixture
def lane(store, tmp_path, monkeypatch):
    from shantytown import pr_auto_merge
    root, _panes, launched = store
    with (root / "shantytown.toml").open("a") as config:
        config.write('[ephemeral.harness_by_job]\nreview = "claude"\n')
    s = SimpleNamespace(root=root, launched=launched, rows=[], reads=[], disarmed=[], error=None, monkeypatch=monkeypatch)
    s.info = dict(state="open", body="no marker", head=dict(ref=f"wt/{OTHER}", sha=HEAD, repo=dict(full_name="o/n")))
    make = cli._tracker

    def read(address, job=None):
        s.reads.append((address, job))
        if s.error:
            raise s.error
        return Answer.complete_read(s.rows, how="test")

    def tracker(a, *args):
        made = make(a, *args)
        made.pull_request_records = read
        return made

    def disarm(*args, **kw):
        s.disarmed.append(args)
        return "unarmed", "offline"
    monkeypatch.setattr(cli, "_tracker", tracker)
    monkeypatch.setattr(cli, "_gh_json", lambda path: [] if "/comments?" in path else s.info)
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **kw: "agent")
    monkeypatch.setattr(pr_auto_merge, "disarm", disarm)

    def drain(*events):
        path = _write(tmp_path / "ev.jsonl", *(events or (_ev(job="review", item=None, pr=168),)))
        return _st(root, "--drain-events", str(path))
    s.drain = drain
    s.jobs = lambda: [(r["job"], r["item"], r["pr"]) for r in eph.records(root) if r["state"] != eph.DONE]
    return s


def test_a_shared_record_starts_the_one_review_on_its_item(lane):
    lane.rows = [waiting(_job())]
    assert lane.drain() == cli.OK
    assert lane.jobs() == [("review", "it-9", 168)] and len(lane.launched) == 1
    assert lane.reads == [("https://github.com/o/n/pull/168", OTHER)]
    assert lane.drain() == cli.OK and len(lane.launched) == 1


@pytest.mark.parametrize("case", ["none", "two", "read", "branch"])
def test_an_unproved_item_stays_pending_and_says_which(lane, capsys, case):
    want = dict(none=pe.ITEMLESS, two=pe.SHARED_CONFLICT + " (it-8, it-9)",
                read=pe.SHARED_UNREAD + " (TimeoutError)", branch=pe.SHARED_UNREAD)[case]
    if case == "two":
        lane.rows = [waiting(_job()), waiting(_job(name=OTHER, item="it-8"))]
    elif case == "read":
        lane.error = TimeoutError("slow")
    elif case == "branch":
        lane.info["head"].pop("ref")
    assert lane.drain() == cli.CANNOT_TELL
    assert want in capsys.readouterr().err
    assert want in pe._ledger(lane.root)[-1]["detail"]
    assert not lane.launched and not pe.settled(lane.root)
    # The next drain asks again, so a repaired record is used without a hand.
    lane.rows, lane.error = [waiting(_job())], None
    lane.info["head"]["ref"] = "feature"
    assert lane.drain() == cli.OK and lane.jobs() == [("review", "it-9", 168)]


def test_a_local_record_or_a_named_item_needs_no_shared_read(lane):
    lane.error = AssertionError("must not be read")
    eph.write(lane.root, dict(name=OTHER, item="it-1", repo="o/n", pr=168, state=eph.DONE, spawned_at=1.0))
    assert lane.drain() == cli.OK
    assert lane.jobs() == [("review", "it-1", 168)] and not lane.reads


def test_an_item_that_the_pull_request_names_needs_no_shared_read(lane):
    assert lane.drain(_ev(job="review", item="it-3", pr=168)) == cli.OK
    assert lane.jobs() == [("review", "it-3", 168)] and not lane.reads


def test_one_failed_read_ends_the_lookups_of_that_drain(lane):
    lane.error = TimeoutError("slow")
    assert lane.drain(*(_ev(job="review", item=None, pr=n) for n in (168, 169, 170))) == cli.CANNOT_TELL
    assert len(lane.reads) == 1
    assert len([r for r in pe._ledger(lane.root) if pe.SHARED_UNREAD in r.get("detail", "")]) == 3


def test_a_branch_in_a_fork_names_no_job(lane):
    lane.info["head"]["repo"] = dict(full_name="someone/n")
    lane.rows = [run(_job(name=OTHER, pr=None))]
    assert lane.drain() == cli.CANNOT_TELL
    assert lane.reads == [("https://github.com/o/n/pull/168", None)] and not lane.launched


@pytest.mark.parametrize("verdict,head,again", [("approve", HEAD, False), ("approve", "b" * 40, True),
                                                ("request-changes", HEAD, False), ("request-changes", "b" * 40, True),
                                                ("failed", HEAD, True)])
def test_a_finished_verdict_by_hand_is_the_one_review(lane, verdict, head, again):
    eph.write(lane.root, dict(name="eph-review-ccc333", job="review", item="it-9", repo="o/n", pr=168, head=head,
                              state=eph.DONE, spawned_at=1.0, result=dict(verdict=verdict, at=2.0)))
    assert lane.drain() == cli.OK
    assert bool(lane.launched) is again and bool(lane.disarmed) is again
    ended = pe.settled(lane.root)[pe.event_id("o/n", 168, HEAD, "review")]
    assert ended["outcome"] == ("admitted" if again else "superseded")
