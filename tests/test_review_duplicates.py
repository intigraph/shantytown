"""One review per pull request head.

Two tickets for one pull request at one head, queued by two requesters for
different items, were both accepted and both launched, one after the other,
the second into a full pool for a head that already had a verdict. Neither
named --head, and the old check keyed on the item.
"""
import json

import pytest

from test_ephemeral import _st, store  # noqa: F401

from shantytown import cli, ephemeral as eph

HEAD, NEW = "a" * 40, "b" * 40


def _pull(head=HEAD):
    return dict(number=3, state="open", head=dict(sha=head, repo={"full_name": "o/n"}),
                base=dict(ref="main", repo={"full_name": "o/n"}))


def _offline(path):
    raise RuntimeError("offline")


def _slots(root, n):
    (root / "shantytown.toml").write_text(
        f"[ephemeral]\nmax_agents = {n}\nunattended = false\n"
        "require_verified_identity = true\nrecruit = false\n")


def _review(root, item, *extra, pr="3"):
    return _st(root, "--ephemeral", "--job", "review", "--item", item, "--harness", "claude",
               "--repo", "o/n", "--pr", pr, *extra)


@pytest.fixture
def forge(store, monkeypatch):
    root = store[0]
    state = {"head": HEAD}
    monkeypatch.setattr(cli, "_gh_json", lambda path: dict(_pull(state["head"]), number=int(path.rsplit("/", 1)[-1])))
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    return root, state, store[2]


def _verdict(root, verdict="approve", head=HEAD, item="it-7"):
    """A finished review of o/n#3 that reported at `head`."""
    from test_ephemeral import _rec
    return _rec(root, job="review", item=item, repo="o/n", pr=3, head=None,
                state=eph.DONE, reviewed_head=head,
                result={"verdict": verdict, "summary": "reviewed"})


def test_the_same_head_queued_twice_refuses_the_second_and_names_the_ticket(forge, capsys):
    root, _state, launched = forge
    assert _review(root, "it-0", pr="9") == cli.OK          # fills the only slot
    assert _review(root, "it-1") == cli.OK
    (queued,) = eph.tickets(root)
    assert queued["seen_head"] == HEAD and queued["head"] is None
    capsys.readouterr()
    # Another requester, another item: the pull request and head are what match.
    assert _review(root, "it-2") == cli.REFUSED
    err = capsys.readouterr().err
    assert queued["id"] in err and "--despite-live" in err and HEAD[:12] in err
    assert [t["id"] for t in eph.tickets(root)] == [queued["id"]] and len(launched) == 1


def test_the_same_head_with_a_live_review_refuses(forge, capsys):
    root, _state, launched = forge
    _slots(root, 2)
    assert _review(root, "it-1") == cli.OK
    (live,) = eph.live(root)
    assert live["head"] == HEAD
    capsys.readouterr()
    assert _review(root, "it-2") == cli.REFUSED
    assert f"{live['name']} (" in capsys.readouterr().err
    assert len(launched) == 1 and eph.tickets(root) == []


def test_a_launching_review_holds_its_head(forge, capsys):
    root, _state, launched = forge
    _slots(root, 2)
    from test_ephemeral import _rec
    held = _rec(root, job="review", item="it-1", repo="o/n", pr=3, head=HEAD, state=eph.LAUNCHING)
    assert _review(root, "it-2") == cli.REFUSED
    assert f"{held['name']} (launching)" in capsys.readouterr().err
    assert launched == []


@pytest.mark.parametrize("verdict", ["approve", "request-changes"])
def test_the_same_head_with_a_reported_verdict_refuses(forge, capsys, verdict):
    root, _state, launched = forge
    done = _verdict(root, verdict)
    assert _review(root, "it-2") == cli.REFUSED
    err = capsys.readouterr().err
    assert done["name"] in err and f"{verdict} verdict" in err
    assert launched == []


def test_a_new_head_is_reviewed_again(forge):
    root, state, launched = forge
    _slots(root, 2)
    _verdict(root)
    assert _review(root, "it-1", "--head", HEAD) == cli.REFUSED
    state["head"] = NEW
    assert _review(root, "it-1") == cli.OK
    assert _review(root, "it-2", "--head", HEAD) == cli.REFUSED   # still the reviewed head
    assert [r["head"] for r in eph.live(root)] == [NEW] and len(launched) == 1


def test_despite_live_admits_a_second_opinion_and_records_why(forge, capsys):
    root, _state, launched = forge
    _slots(root, 2)
    done = _verdict(root)
    assert _review(root, "it-2", "--despite-live", "  ") == cli.REFUSED
    assert _review(root, "it-2", "--despite-live", "second opinion on the lock change") == cli.OK
    (rec,) = eph.live(root)
    assert rec["despite_live"]["reason"] == "second opinion on the lock change"
    assert rec["despite_live"]["by"] == "boss"
    assert any(done["name"] in h for h in rec["despite_live"]["held"])
    assert len(launched) == 1


def test_an_unreadable_head_is_unknown_and_let_through(forge, monkeypatch, capsys):
    root, _state, launched = forge
    def offline(path):
        raise RuntimeError("offline")
    monkeypatch.setattr(cli, "_gh_json", offline)
    _verdict(root)          # at HEAD, but nobody can say the PR is still there
    assert _review(root, "it-0", pr="9") == cli.OK
    assert "review head UNKNOWN" in capsys.readouterr().err
    assert _review(root, "it-1") == cli.OK
    assert _review(root, "it-2") == cli.OK
    queued = eph.tickets(root)
    assert len(queued) == 2 and len(launched) == 1
    assert all(t["head_pin"].startswith("UNKNOWN: ") and "seen_head" not in t for t in queued)


def test_the_drain_launches_a_second_opinion_queued_despite_a_live_review(forge, capsys):
    root, _state, _launched = forge
    assert _review(root, "it-1") == cli.OK
    (first,) = eph.live(root)
    assert _review(root, "it-2", pr="9") == cli.OK           # a different PR: queued
    assert _review(root, "it-3", "--despite-live", "a second look") == cli.OK
    waiting = {t["item"]: t for t in eph.tickets(root)}
    assert set(waiting) == {"it-2", "it-3"}
    # The live review reports at the head the it-3 ticket was queued for.
    rec = eph.read(root, first["name"])
    rec.update(reviewed_head=HEAD, result={"verdict": "approve", "summary": "ok"})
    eph.write(root, rec)
    assert _st(root, "--stop", first["name"]) == cli.OK
    _slots(root, 3)
    capsys.readouterr()
    _st(root, "--drain")
    # The deliberate second opinion and the other PR both launch.
    assert sorted(r["item"] for r in eph.live(root)) == ["it-2", "it-3"]
    assert eph.tickets(root) == []


def test_the_drain_drops_an_overtaken_ticket_with_a_line_on_its_item(forge, monkeypatch, capsys):
    root, _state, launched = forge
    comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, actor=None: lambda item, body: comments.append((item, body)))
    assert _review(root, "it-0", pr="9") == cli.OK           # fills the only slot
    (blocker,) = eph.live(root)
    assert _review(root, "it-1") == cli.OK
    (ticket,) = eph.tickets(root)
    # While it waits, another review reports a verdict at the head it was queued for.
    done = _verdict(root)
    assert _st(root, "--stop", blocker["name"]) == cli.OK
    capsys.readouterr()
    _st(root, "--drain")
    err = capsys.readouterr().err
    assert ticket["id"] in err and done["name"] in err
    assert eph.tickets(root) == [] and len(launched) == 1
    assert [r for r in eph.live(root)] == []
    (line,) = [body for item, body in comments if item == "it-1"]
    assert ticket["id"] in line and done["name"] in line


def test_ledger_helpers_match_on_pr_and_head_not_item(tmp_path):
    from test_ephemeral import _rec
    job = _rec(tmp_path, job="review", item="it-1", repo="o/n", pr=3, head=HEAD, state=eph.LIVE)
    assert eph.review_holders(tmp_path, "o/n", 3, HEAD) == [f"{job['name']} (live)"]
    assert eph.review_holders(tmp_path, "o/n", "3", HEAD) == [f"{job['name']} (live)"]
    assert eph.review_holders(tmp_path, "o/n", 3, NEW) == []
    assert eph.review_holders(tmp_path, "o/n", 3, None) == []
    assert eph.review_holders(tmp_path, "o/n", 3, HEAD, forge="forgejo") == []
    assert eph.review_holders(tmp_path, "o/n", 3, HEAD, superseded=job["name"]) == []
    assert eph.review_verdicts_at(tmp_path, "o/n", 3, HEAD) == []     # no result yet
    rec = eph.read(tmp_path, job["name"])
    rec.update(state=eph.DONE, result={"verdict": "approve", "summary": "ok"})
    eph.write(tmp_path, rec)
    assert eph.review_verdicts_at(tmp_path, "o/n", 3, HEAD) == [
        f"{job['name']} (approve verdict at {HEAD[:12]})"]
    rec.update(reviewed_head=NEW)
    eph.write(tmp_path, rec)
    assert eph.review_verdicts_at(tmp_path, "o/n", 3, HEAD) == []
    assert len(eph.review_verdicts_at(tmp_path, "o/n", 3, NEW)) == 1
    rec.update(result={"verdict": "blocked", "summary": "no"})
    eph.write(tmp_path, rec)
    assert eph.review_verdicts_at(tmp_path, "o/n", 3, NEW) == []
    assert json.dumps(eph.review_verdicts_at(tmp_path, "o/n", 3, None)) == "[]"


def test_drain_launches_first_review_even_when_head_stays_unknown(forge, monkeypatch, capsys):
    root, _, launched = forge
    assert _review(root, "it-0", pr="9") == cli.OK
    monkeypatch.setattr(cli, "_gh_json", _offline)
    assert _review(root, "it-1") == cli.OK
    (ticket,) = eph.tickets(root)
    capsys.readouterr()
    _slots(root, 2)
    assert _st(root, "--drain") == cli.OK
    assert "review head UNKNOWN" in capsys.readouterr().err
    (review,) = [r for r in eph.live(root) if r["pr"] == 3]
    assert review["ticket"] == ticket["id"]
    assert review["head"] is None and review["head_pin"].startswith("UNKNOWN: ")
    assert len(launched) == 2 and not eph.tickets(root)


@pytest.mark.parametrize("reported", [False, True])
def test_drain_defers_unknown_reviews_until_recovery(forge, monkeypatch, reported):
    root, _, launched = forge
    assert _review(root, "it-0", pr="9") == cli.OK
    reads = []

    def offline(path):
        reads.append(path)
        raise RuntimeError("offline")

    with monkeypatch.context() as outage:
        outage.setattr(cli, "_gh_json", offline)
        assert _review(root, "it-1") == cli.OK
        assert _review(root, "it-2") == cli.OK
        ids = [t["id"] for t in eph.tickets(root)]
        assert len(ids) == 2
        if reported:
            _verdict(root)
        _slots(root, 3)
        for _ in range(2):
            reads.clear()
            _st(root, "--drain")
            assert len(launched) == 1
            assert [t["id"] for t in eph.tickets(root)] == ids
            assert all(t["state"] == eph.QUEUED for t in eph.tickets(root))
            assert reads.count("repos/o/n/pulls/3") == 2

    _st(root, "--drain")
    assert eph.tickets(root) == []
    assert [r["head"] for r in eph.live(root) if r["pr"] == 3] == ([] if reported else [HEAD])
    assert len(launched) == (1 if reported else 2)


def test_later_second_opinion_preserves_the_original_review(forge):
    root, _, launched = forge
    assert _review(root, "it-0", pr="9") == cli.OK
    assert _review(root, "it-1") == cli.OK
    assert _review(root, "it-2", "--despite-live", "check independently") == cli.OK
    assert [t["item"] for t in eph.tickets(root)] == ["it-1", "it-2"]
    _slots(root, 3)
    _st(root, "--drain")
    assert eph.tickets(root) == []
    assert len(launched) == 3
    jobs = {r["item"]: r for r in eph.live(root)}
    first = jobs["it-1"]
    assert first["head"] == jobs["it-2"]["head"] == HEAD
    assert jobs["it-2"]["despite_live"] == {
        "reason": "check independently", "by": "boss", "held": [f"{first['name']} (live)"]}


@pytest.mark.parametrize("recovering", [False, True])
def test_urgent_second_opinion_waits_without_blocking_other_reviews(
        forge, store, monkeypatch, recovering, capsys):
    root, _, launched = forge
    assert _review(root, "it-0", pr="9") == cli.OK
    pin = ("--head", HEAD) if recovering else ()
    assert _review(root, "it-1", *pin, "--priority", "2") == cli.OK
    (root / "crew" / "other.json").write_text(json.dumps({"role": "lead", "reports_to": "boss"}))
    store[1].verified_actor = "other"
    with monkeypatch.context() as outage:
        if recovering:
            outage.setattr(cli, "_gh_json", _offline)
        assert _review(root, "it-2", "--priority", "0", "--despite-live", "fresh eyes") == cli.OK
        if recovering:
            assert not eph.tickets(root)[0].get("seen_head")
    store[1].verified_actor = "boss"
    assert _review(root, "it-3", "--priority", "1", pr="8") == cli.OK
    second_ticket, _, original_ticket = eph.tickets(root)
    assert [(t["item"], t["priority"]) for t in eph.tickets(root)] == [
        ("it-2", 0), ("it-3", 1), ("it-1", 2)]

    _slots(root, 2)
    assert _st(root, "--drain") == cli.OK
    assert [t["id"] for t in eph.tickets(root)] == [second_ticket["id"], original_ticket["id"]]
    assert all(t["state"] == eph.QUEUED for t in eph.tickets(root))
    if recovering:
        assert capsys.readouterr().err.count("waiting for the original review") == 1
    _slots(root, 3)
    assert _st(root, "--drain") == cli.OK
    assert [t["item"] for t in eph.tickets(root)] == ["it-2"]
    jobs = {r["item"]: r for r in eph.live(root)}
    assert set(jobs) == {"it-0", "it-3", "it-1"}
    _slots(root, 4)
    assert _st(root, "--drain") == cli.OK
    assert not eph.tickets(root) and len(launched) == 4
    second = next(r for r in eph.live(root) if r["item"] == "it-2")
    first = jobs["it-1"]
    assert first["head"] == second["head"] == HEAD
    assert second["despite_live"] == {
        "reason": "fresh eyes", "by": "other", "held": [f"{first['name']} (live)"]}


@pytest.mark.parametrize("recovering", [False, True])
def test_second_opinion_on_another_head_does_not_wait(forge, monkeypatch, recovering):
    root, state, _ = forge
    assert _review(root, "it-0", pr="9") == cli.OK
    assert _review(root, "it-1", "--head", HEAD, "--priority", "2") == cli.OK
    state["head"] = NEW
    with monkeypatch.context() as outage:
        pin = () if recovering else ("--head", NEW)
        if recovering:
            outage.setattr(cli, "_gh_json", _offline)
        assert _review(root, "it-2", *pin, "--priority", "0", "--despite-live", "delta") == cli.OK
    _slots(root, 2)
    assert _st(root, "--drain") == cli.OK
    assert [t["item"] for t in eph.tickets(root)] == ["it-1"]
    assert [(r["item"], r["head"]) for r in eph.live(root) if r["pr"] == 3] == [("it-2", NEW)]
