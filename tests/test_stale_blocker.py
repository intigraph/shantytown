"""A chase task is never admitted against a blocker the operator holds."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shantytown import config, operator_policy, stale_blocker

NOW = datetime(2026, 1, 3, tzinfo=timezone.utc)


def _row(item, **extra):
    row = dict(id=item, dependencies=[], dependency_count=0, status="open", revision=4,
               issue_type="task", defer_until=None, lane="next", title="fix the thing",
               labels=[], assignee="worker", gates={"status": "exact", "gates": []},
               external_blockers={"status": "exact", "blockers": []}, comments_total=0,
               updated_at="2026-01-01T00:00:00+00:00")
    row.update(extra)
    return row


def _adapter(blocker):
    parent = _row("parent", status="blocked", dependency_count=1,
                  dependencies=[{"dependency_type": "blocks", "id": "blocker", "status": "open"}])
    rows = {"parent": parent, "blocker": blocker}
    return SimpleNamespace(show=lambda item: SimpleNamespace(exact=lambda: rows[item]),
                           ruling_comments=lambda item: [])


def _check(labels):
    blocker = _row("blocker", labels=labels)
    event = {"dependent": "parent", "item": "blocker", "revision": 4}
    return stale_blocker.check(_adapter(blocker), event, {"assignee": "worker", "labels": labels}, now=NOW)


def test_an_eligible_stale_blocker_is_admitted():
    assert _check(["backend"]) is None


@pytest.mark.parametrize("label", ["needs-operator", "decision-operator", "Decision-Operator",
                                   "blocked:needs-operator", "needs-operator-decision", "desk"])
def test_default_operator_labels_hold_the_blocker(label):
    assert _check([label]) == ("superseded", "blocker no longer eligible")


@pytest.mark.parametrize("label", ["needs-reviewer", "decision-reviewer", "blocked:needs-reviewer",
                                   "needs-reviewer-decision"])
def test_configured_operator_labels_hold_the_blocker(label, monkeypatch):
    monkeypatch.setattr(operator_policy, "current", lambda root=None: config.OperatorPolicy(name="reviewer"))
    assert _check([label]) == ("superseded", "blocker no longer eligible")
    assert _check(["needs-operator-x"]) is None
