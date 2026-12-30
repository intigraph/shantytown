import json

import pytest

from shantytown import ephemeral as eph, pr_events as pe, review_outcomes


A, B, C = (x * 40 for x in "abc")
PR = dict(repo="private/project", pr=17, head=A)
REVIEW = dict(PR, job="review", result=dict(verdict="approve", optional_followups=0))
PROOF = dict(PR, verified=True, base="main", merge_commit=C)
RED = dict(PR, job="task", pr=None, head=C, branch="main", failing=["private check"],
           outcome="admitted")


def snapshot(root, jobs=(), events=None):
    folder = eph.ledger_dir(root)
    folder.mkdir()
    for index, row in enumerate(jobs):
        name = f"rex-{index:06x}"
        (folder / f"{name}.json").write_text(json.dumps(dict(row, name=name)))
    if events is not None:
        pe.ledger_path(root).write_text("".join(json.dumps(row) + "\n" for row in events))
    return folder


def test_anonymous_review_and_repair_counts(tmp_path):
    admission = dict(PR, job="review", outcome="admitted")
    repair = dict(PR, job="task", recruit=dict(source="chaski:pr-changes-requested"),
                  result=dict(verdict="done"))
    folder = snapshot(tmp_path, [
        dict(REVIEW, result=dict(verdict="request-changes", optional_followups=2,
                                 summary="secret message")),
        dict(REVIEW, head=B, reviewed_head=A), dict(REVIEW, landing=dict(head=B, state="merged")),
        repair, dict(repair, recruit=dict(source="chaski:pr-ci-red")),
        dict(repair, result=dict(verdict="blocked")),
    ], [admission, admission])
    month = folder / "archive" / "2026-01"
    month.mkdir(parents=True)
    first = folder / "rex-000000.json"
    first.rename(month / first.name)
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert review_outcomes.report(tmp_path) == dict(
        sources=dict(jobs="read", events="read"),
        prs=[dict(review_rounds=2, admitted_review_rounds=1, repeated_same_head_verdicts=1,
                  repeated_same_head_comments=None, optional_followups=2, blocker_repairs=1, merged=True, post_merge_ci_red=None)])
    assert before == {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("change", [{}, {"head": A}, {"branch": "other"}, {"pr": 17},
                                    {"forge": "forgejo"}, {"repo": "other/project"}])
def test_only_exact_merge_commit_red_is_evidence(tmp_path, change):
    snapshot(tmp_path, [dict(REVIEW, terminal_reconciliation=dict(merge=PROOF)),
                        dict(REVIEW, terminal_merge=PROOF)], [dict(RED, **change)])
    row, = review_outcomes.report(tmp_path)["prs"]
    assert row["merged"] is True
    assert row["post_merge_ci_red"] is (None if change else True)


def test_missing_is_distinct_from_zero_and_scopes_do_not_collide(tmp_path):
    assert review_outcomes.report(tmp_path)["sources"] == dict(jobs="unknown", events="unknown")
    snapshot(tmp_path, [REVIEW, dict(REVIEW, forge="forgejo", head=None,
                                    result=dict(verdict="approve", summary="private")),
                        dict(REVIEW, pr=18, landing=dict(state="enqueued"))])
    result = review_outcomes.report(tmp_path)
    assert result["sources"]["events"] == "unknown"
    rows = result["prs"]
    assert len(rows) == 3
    assert [r["optional_followups"] for r in rows].count(0) == 2
    assert all(r["merged"] is None and r["admitted_review_rounds"] is None for r in rows)
    missing, = [r for r in rows if r["optional_followups"] is None]
    assert missing["review_rounds"] is missing["repeated_same_head_verdicts"] is None


def test_damaged_snapshot_does_not_claim_clean_history(tmp_path):
    folder = snapshot(tmp_path, [REVIEW], [dict(PR, job="merge", outcome="admitted",
                                               auto_merge_execution=dict(after="merged"))])
    (folder / "rex-000001.json").write_text("secret broken record")
    result = review_outcomes.report(tmp_path)
    assert result["sources"]["jobs"] == "unknown"
    row, = result["prs"]
    assert row["merged"] is True
    assert row["review_rounds"] is row["blocker_repairs"] is None
    assert "secret" not in json.dumps(result)


def posted(comment_id, head=A, verdict="approve"):
    return dict(REVIEW, head=head, result=dict(verdict=verdict, summary="private finding"),
                review_comment=dict(state="posted", id=comment_id, verdict=verdict,
                                    head=head, url="https://private.example/comment"))


def test_comment_replays_and_distinct_posts_are_anonymous(tmp_path):
    jobs = [posted(91821), posted(91821), posted(91822), posted(91823, B),
            posted(91824, verdict="request-changes")]
    snapshot(tmp_path, jobs)
    row, = review_outcomes.report(tmp_path)["prs"]
    assert row == dict(admitted_review_rounds=None, review_rounds=2,
                       repeated_same_head_verdicts=3, repeated_same_head_comments=1,
                       optional_followups=None, blocker_repairs=0, merged=None,
                       post_merge_ci_red=None)


@pytest.mark.parametrize("change", [{}, {"state": "unknown"}, {"head": B},
                                    {"verdict": "request-changes"}, {"id": True}])
def test_only_complete_posted_receipts_establish_zero_repeats(tmp_path, change):
    second = posted(31)
    second["review_comment"].update(change)
    snapshot(tmp_path, [posted(31), second])
    row, = review_outcomes.report(tmp_path)["prs"]
    assert row["repeated_same_head_comments"] == (None if change else 0)


@pytest.mark.parametrize("proof", [None, dict(PROOF, verified=False), dict(PROOF, head=B),
                                   dict(PROOF, pr=18), dict(PROOF, merge_commit=None)])
def test_unverified_merge_cannot_link_regression(tmp_path, proof):
    snapshot(tmp_path, [dict(REVIEW, terminal_merge=proof)], [RED])
    row, = review_outcomes.report(tmp_path)["prs"]
    assert row["merged"] is row["post_merge_ci_red"] is None


@pytest.mark.parametrize("events", [None, [], [dict(RED, failing=[])],
                                    [dict(RED, failing=[None])], [dict(RED, outcome="held")]])
def test_missing_regression_evidence_is_unknown(tmp_path, events):
    snapshot(tmp_path, [dict(REVIEW, terminal_merge=PROOF)], events)
    row, = review_outcomes.report(tmp_path)["prs"]
    assert row["merged"] is True
    assert row["post_merge_ci_red"] is None


def test_conflicting_merge_commits_cannot_link_regression(tmp_path):
    snapshot(tmp_path, [dict(REVIEW, terminal_merge=PROOF),
                        dict(REVIEW, terminal_merge=dict(PROOF, merge_commit=B))], [RED])
    row, = review_outcomes.report(tmp_path)["prs"]
    assert row["post_merge_ci_red"] is None
