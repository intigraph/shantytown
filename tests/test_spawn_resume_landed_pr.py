"""Resuming a merged draft requires a deliberate follow-up.

task_checkpoint.resume() adopts the latest earlier job's published PR for the
item. Once that PR merged, the strict publication binding refused every later
task spawn with "actual internal in-repository PR head branch is unproved"."""
import pytest

from shantytown import cli
from shantytown import ephemeral as eph


def _rec(**extra):
    return {"job": "task", "repo": "acme/widget", "forge": "github", "pr": 41,
            "resumed_from": "eph-task-abc123", **extra}


def _api(info=None, error=None):
    def factory(_rec):
        def get(path):
            assert path == "repos/acme/widget/pulls/41"
            if error:
                raise error
            return info
        return get
    return factory


@pytest.mark.parametrize("info, reason", [
    ({"number": 41, "state": "closed", "merged": True}, "merged"),
    ({"number": 41, "state": "closed", "merged": False}, "closed"),
])
def test_a_landed_or_closed_resumed_pr_is_dropped_and_recorded(monkeypatch, info, reason):
    monkeypatch.setattr(cli, "_lifecycle_api", _api(info))
    rec = _rec()
    if reason == "merged":
        with pytest.raises(eph.Refused, match="already merged"):
            cli._spawn_drop_landed_resume(rec)
        assert rec["pr"] == 41
        rec["preflight_overrides"] = {"landed": "next slice"}
    cli._spawn_drop_landed_resume(rec)
    assert "pr" not in rec and "resumed_from" not in rec
    assert rec["resume_skipped"] == {"pr": 41, "from": "eph-task-abc123", "reason": reason}


def test_an_open_resumed_pr_is_kept_for_the_strict_binding(monkeypatch):
    monkeypatch.setattr(cli, "_lifecycle_api", _api({"number": 41, "state": "open", "merged": False}))
    rec = _rec()
    cli._spawn_drop_landed_resume(rec)
    assert rec["pr"] == 41 and rec["resumed_from"] == "eph-task-abc123" and "resume_skipped" not in rec


def test_an_explicit_or_linked_pr_is_never_dropped(monkeypatch):
    def boom(_rec):
        raise AssertionError("no forge read for a PR that was not resumed")
    monkeypatch.setattr(cli, "_lifecycle_api", boom)
    rec = _rec()
    rec.pop("resumed_from")
    cli._spawn_drop_landed_resume(rec)
    assert rec["pr"] == 41


def test_an_unreadable_resumed_pr_refuses_and_keeps_the_pr(monkeypatch):
    monkeypatch.setattr(cli, "_lifecycle_api", _api(error=RuntimeError("down")))
    rec = _rec()
    with pytest.raises(eph.Refused):
        cli._spawn_drop_landed_resume(rec)
    assert rec["pr"] == 41


def test_a_mismatched_pr_number_is_not_treated_as_landed(monkeypatch):
    monkeypatch.setattr(cli, "_lifecycle_api", _api({"number": 99, "state": "closed", "merged": True}))
    rec = _rec()
    cli._spawn_drop_landed_resume(rec)
    assert rec["pr"] == 41
