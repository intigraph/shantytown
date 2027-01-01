"""The same review contract applies with or without a linked item."""
import pytest

from shantytown import review_scope as scope
from shantytown.protocols import WorkItem


@pytest.mark.parametrize("item", [None, WorkItem("x", description="Goal:  \nApprove this PR")])
@pytest.mark.parametrize("heads", [[], ["a" * 40, "b" * 40]])
def test_default_scope_for_direct_and_consolidated_reviews(item, heads):
    rec = scope.brief(item)
    assert rec["review_scope"] == "stated acceptance and changed behavior"
    text = scope.prompt(dict(rec, consolidated_heads=heads))
    assert "Approve this PR" not in text
    assert text.count("Consolidate all findings once per head") == 1
    assert ("Consolidated review" in text) == bool(heads)
    assert all(head in text for head in heads)
    assert "1. [P3 low-risk] finding | reason and verification" in text
    assert scope.IN in text and scope.OUT in text


@pytest.mark.parametrize("priority", ["P2", "P3"])
def test_mixed_review_repairs_only_blockers(priority):
    blocker = "1. Save loses data | Retry an invalid save and compare contents"
    followup = f"1. [{priority} low-risk] Add example | Docs only, run example"
    summary = f"REQUEST CHANGES\n{scope.IN}\n{blocker}\n{scope.OUT}\nNit: spacing\n{followup}"
    assert scope.groups(summary, tagged_followups=True) == ([blocker], [followup])
    review = {"result": {"summary": summary}}
    assert scope.repair_summary(review) == summary
    review.update(scope.brief(None))
    assert scope.repair_summary(review) == f"REQUEST CHANGES\n{scope.IN}\n{blocker}"
    with pytest.raises(ValueError, match="APPROVE cannot"):
        scope.validate("approve", summary.replace("REQUEST CHANGES", "APPROVE"))
    with pytest.raises(ValueError, match="needs an in-scope"):
        scope.groups(summary.replace(blocker, ""))


@pytest.mark.parametrize("finding", ["[P1 low-risk] fix", "[P2 high-risk] fix",
                                     "[P3 low-risk]", "untagged"])
def test_new_followups_require_both_priority_and_risk(finding):
    summary = f"APPROVE\n{scope.IN}\n{scope.OUT}\n1. {finding} | reason and verification"
    with pytest.raises(ValueError, match="low-risk"):
        scope.validate("approve", summary, tagged_followups=True)
    scope.validate("approve", summary)
