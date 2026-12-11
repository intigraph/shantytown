"""External hold labels must fence every automatic worker selection path."""
import pytest

from shantytown.feed_check import dispatchable, hauls
from shantytown.stop_event import _assigned_to


@pytest.mark.parametrize("status", ["open", "in_progress"])
@pytest.mark.parametrize("label", ["blocked:external", " BLOCKED:EXTERNAL "])
def test_external_hold_without_defer_is_not_refed(status, label):
    held = dict(id="held", title="Await external event", assignee="project/crew/worker",
                status=status, labels=[label], defer_until=None,
                notes="resume_when: named external event")
    ready = dict(id="ready", title="Runnable work", assignee="worker", status="open")
    original = held.copy()
    for _ in range(2):
        assert _assigned_to("worker", [held, ready]) == [ready]
        assert hauls([ready], [held]) == {"worker": ["ready"]}
        assert hauls([held, ready]) == {"worker": ["ready"]}
        assert hauls([held]) == {}
        assert dispatchable(set(), [dict(held, assignee=None)]) == []
    assert held == original

    held["labels"] = []
    assert _assigned_to("worker", [held]) == [held]
    assert hauls([held]) == {"worker": ["held"]}
    assert dispatchable(set(), [dict(held, assignee=None)]) == [
        ("held", "Await external event")]
