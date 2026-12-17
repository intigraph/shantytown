"""Review ruling B: an outstanding REQUEST CHANGES blocks a
merge, in every repo and review mode, until a LATER review verdict at the
CURRENT head approves. No new required review: a PR nobody reviewed still
merges on green under reviewMode "none"."""
import pytest

from shantytown import ephemeral as eph

OLD = "3b6ab0906d295c4ac2c58b7dceddd5886ca61dcf"   # seeds#468, the reviewed head
NEW = "7c70c3f8dcd9e8fd27475aa1280fa706fd10e179"   # seeds#468, the merged head


def _pr(head=NEW):
    return {"head": {"sha": head}, "state": "open", "merged": False, "draft": False,
            "author_association": "OWNER", "labels": [], "user": {"login": "legacy-owner"}}


def _comment(word, head, at, assoc="OWNER"):
    return {"user": {"login": "legacy-owner"}, "author_association": assoc, "created_at": at,
            "body": f"{word} at head {head}\n\nnon-author review by eph-review-x\n"}


def _review(state, head, at, login="reviewer"):
    return {"user": {"login": login}, "state": state, "commit_id": head, "submitted_at": at}


def gate(comments=(), reviews=(), verdict=None, mode="none", head=NEW):
    return eph.auto_merge_gate(head, _pr(head), list(reviews), verdict, mode,
                               repo="o/n", comments=list(comments))


def test_seeds_468_timeline_is_refused_with_the_standing_request_named():
    # 16:16:52Z REQUEST CHANGES at 3b6ab09; 16:30:49Z push 7c70c3f; no re-review.
    # The pre-fix gate ALLOWED this (reviewMode none, no forge review).
    why = gate([_comment("REQUEST CHANGES", OLD, "2026-12-12T16:16:52Z")])
    assert why.startswith("an outstanding REQUEST CHANGES")
    assert "verdict comment" in why and OLD[:12] in why and "2026-12-12T16:16:52Z" in why
    assert NEW[:12] in why
    # The later APPROVE at the merged head (eph-review-c5ac07, 17:56:20Z) clears it.
    assert gate([_comment("REQUEST CHANGES", OLD, "2026-12-12T16:16:52Z"),
                 _comment("APPROVE", NEW, "2026-12-12T17:56:20Z")]) == ""


def test_request_changes_then_approve_at_current_head_is_allowed():
    assert gate([_comment("REQUEST CHANGES", NEW, "2026-12-12T10:00:00Z"),
                 _comment("APPROVE", NEW, "2026-12-12T11:00:00Z")]) == ""


def test_request_changes_then_approve_at_an_older_head_is_refused():
    why = gate([_comment("REQUEST CHANGES", OLD, "2026-12-12T10:00:00Z"),
                _comment("APPROVE", OLD, "2026-12-12T11:00:00Z")])
    assert why.startswith("an outstanding REQUEST CHANGES")


def test_approve_before_the_request_does_not_clear_it():
    why = gate([_comment("APPROVE", NEW, "2026-12-12T09:00:00Z"),
                _comment("REQUEST CHANGES", NEW, "2026-12-12T10:00:00Z")])
    assert why.startswith("an outstanding REQUEST CHANGES")


def test_the_latest_request_is_the_one_that_must_be_cleared():
    why = gate([_comment("REQUEST CHANGES", OLD, "2026-12-12T08:00:00Z"),
                _comment("APPROVE", NEW, "2026-12-12T09:00:00Z"),
                _comment("REQUEST CHANGES", NEW, "2026-12-12T10:00:00Z")])
    assert "2026-12-12T10:00:00Z" in why


def test_no_reviews_at_all_with_review_mode_none_is_unchanged():
    assert gate([]) == ""
    assert gate([{"user": {"login": "x"}, "author_association": "OWNER",
                  "created_at": "2026-12-12T10:00:00Z", "body": "LGTM, CI is green"}]) == ""


def test_github_changes_requested_path_is_unchanged():
    why = gate(reviews=[_review("CHANGES_REQUESTED", NEW, "2026-12-12T10:00:00Z")])
    assert why == "a reviewer's latest review requests changes"


def test_github_review_request_on_old_head_needs_current_head_approval():
    rc = _review("CHANGES_REQUESTED", OLD, "2026-12-12T10:00:00Z")
    # The same reviewer's later approval of the OLD head no longer clears it.
    assert gate(reviews=[rc, _review("APPROVED", OLD, "2026-12-12T11:00:00Z")]).startswith(
        "an outstanding REQUEST CHANGES (review by reviewer")
    assert gate(reviews=[rc, _review("APPROVED", NEW, "2026-12-12T11:00:00Z")]) == ""


def test_dismissed_review_is_not_a_standing_request():
    assert gate(reviews=[_review("DISMISSED", OLD, "2026-12-12T10:00:00Z")]) == ""


def test_signed_verdict_history_counts_across_heads():
    history = [{"verdict": "changes", "head": OLD, "at": "2026-12-12T10:00:00Z", "by": "eph-review-a"}]
    verdict = {"approved": False, "approvals": [], "blocking": [], "history": history}
    assert "signed verdict by eph-review-a" in gate(verdict=verdict)
    cleared = {**verdict, "history": history + [
        {"verdict": "approve", "head": NEW, "at": "2026-12-12T11:00:00Z", "by": "eph-review-b"}]}
    assert gate(verdict=cleared) == ""


def test_outside_or_quoted_verdict_text_is_not_a_verdict():
    outside = _comment("REQUEST CHANGES", OLD, "2026-12-12T10:00:00Z", assoc="NONE")
    quoted = dict(_comment("APPROVE", OLD, "2026-12-12T10:00:00Z"))
    quoted["body"] = "> REQUEST CHANGES at head " + OLD + "\nresolved"
    assert gate([outside, quoted]) == ""


@pytest.mark.parametrize("mode", ["none", "non-author"])
def test_rule_applies_in_every_review_mode(mode):
    why = gate([_comment("REQUEST CHANGES", OLD, "2026-12-12T10:00:00Z")], mode=mode)
    assert why.startswith("an outstanding REQUEST CHANGES")


def test_merge_job_gate_passes_comments_through():
    rec = {"job": "merge", "state": eph.LIVE, "repo": "o/n", "head": NEW}
    checks = [{"name": "test", "status": "completed", "conclusion": "success"}]
    why = eph.merge_gate(rec, NEW, _pr(), [], checks, None, "none",
                         comments=[_comment("REQUEST CHANGES", OLD, "2026-12-12T10:00:00Z")])
    assert why.startswith("an outstanding REQUEST CHANGES")


def test_incomplete_comment_history_is_refused():
    with pytest.raises(eph.Refused, match="complete comment history is unproved"):
        eph.pr_comments(lambda path: [{}] * 100, "o/n", 5)
    with pytest.raises(eph.Refused, match="complete comment history is unproved"):
        eph.pr_comments(lambda path: {"message": "nope"}, "o/n", 5)
    assert eph.pr_comments(lambda path: [], "o/n", 5) == []


def test_history_reads_signed_verdicts_at_every_head():
    pytest.importorskip("rdflib")
    from test_gate_verdict import FakeQuipu, GRAPH, NODE, SEED, SIGNER, _record
    from shantytown import gate_verdict as gv
    q = FakeQuipu()
    q.register(SIGNER, SEED)
    signers = {SIGNER: gv.public_key(SEED).hex()}
    gv.write_authorship(quipu=q, graph=GRAPH, node_id=NODE, agent="lex")
    gv.write(_record(head=OLD, outcome="changes", by="eph-review-a",
                     recorded_at="2026-12-12T10:00:00Z"),
             quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    gv.write(_record(head=NEW, outcome="approve", by="eph-review-b",
                     recorded_at="2026-12-12T11:00:00Z"),
             quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    rows = gv.history(q, repo="o/n", pr=5, node_id=NODE, graph=GRAPH, signers=signers)
    assert sorted((r["verdict"], r["head"], r["by"]) for r in rows) == [
        ("approve", NEW, "eph-review-b"), ("changes", OLD, "eph-review-a")]
    # The current head's approval alone says approved; the history is what
    # carries the old-head request into the gate, and the later approval clears it.
    now = gv.approval(q, repo="o/n", pr=5, node_id=NODE, head=NEW, graph=GRAPH, signers=signers)
    assert now["approved"] and gate(verdict={**now, "history": rows}) == ""
    assert gate(verdict={**now, "history": [r for r in rows if r["verdict"] == "changes"]}) != ""
