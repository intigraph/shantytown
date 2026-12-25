"""A task spawn refuses a PR its item's last report already called done.

A refill loop over the ready list relaunched items whose last task job had
reported done on a still-open PR. Spawn adopted that PR and each new job worked
a head that had nothing left to do. The guard must say no at the same head and
step aside for new commits, red CI, a changes-requested review since the
report, or a recorded --despite-done."""
from types import SimpleNamespace

import pytest

from shantytown import ci_red_notify, cli, spawn_preflight
from shantytown import ephemeral as eph

HEAD = "a" * 40
NEW = "b" * 40
ENDED = 1_700_000_000.0


def _prior(root, *, name="eph-task-prior-1", verdict="done", head=HEAD, pr=41,
           cause="report", ended=ENDED):
    rec = {"name": name, "job": "task", "item": "it-1", "repo": "acme/widget",
           "forge": "github", "pr": pr, "state": eph.DONE, "spawned_at": ended - 60,
           "ended_at": ended, "result": {"verdict": verdict, "cause": cause, "summary": "s"},
           "end_publication": {"state": "published", "head": head, "pr": pr}}
    eph.write(root, rec)
    return rec


def _launch(head=HEAD):
    return ({"name": "eph-task-new-2", "job": "task", "item": "it-1", "repo": "acme/widget",
             "forge": "github", "pr": 41},
            {"repo": "acme/widget", "pr": 41, "branch": "wt/x", "head": head})


@pytest.fixture
def forge(monkeypatch):
    state = {"failing": [], "reviews": [], "reads": [],
             "pull": {"head": {"sha": HEAD}, "mergeable": True, "mergeable_state": "clean"}}

    def api(path, *rest):
        state["reads"].append(path)
        if path == "repos/acme/widget/pulls/41":
            return state["pull"]
        assert path.startswith("repos/acme/widget/pulls/41/reviews")
        return state["reviews"]

    def checks(ev, _api):
        state["reads"].append(("checks", ev["head"]))
        if state["failing"] is None:
            raise RuntimeError("forge down")
        return state["failing"]

    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg=None: api)
    monkeypatch.setattr(ci_red_notify, "checks", checks)
    return state


def _guard(root, rec, binding, despite=None):
    cli._spawn_done_head_guard(SimpleNamespace(root=root), rec, binding,
                               despite=despite, actor="sattler")


def test_same_head_done_report_refuses_naming_job_pr_and_head(tmp_path, forge):
    _prior(tmp_path)
    rec, binding = _launch()
    with pytest.raises(eph.Refused) as refused:
        _guard(tmp_path, rec, binding)
    text = str(refused.value)
    assert "eph-task-prior-1" in text and "acme/widget#41" in text and HEAD in text
    assert "--despite-done REASON" in text and "nothing was launched" in text


def test_unknown_ci_does_not_lift_the_hold(tmp_path, forge):
    _prior(tmp_path)
    forge["failing"] = None
    with pytest.raises(eph.Refused, match="CI UNKNOWN"):
        _guard(tmp_path, *_launch())


def test_a_new_head_launches_without_forge_reads(tmp_path, forge):
    _prior(tmp_path)
    _guard(tmp_path, *_launch(NEW))
    assert forge["reads"] == []


def test_red_ci_on_the_head_launches(tmp_path, forge):
    _prior(tmp_path)
    forge["failing"] = ["tests (3.14)"]
    _guard(tmp_path, *_launch())
    assert ("checks", HEAD) in forge["reads"]


def test_a_changes_requested_review_since_the_report_launches(tmp_path, forge):
    _prior(tmp_path)
    forge["reviews"] = [{"state": "CHANGES_REQUESTED", "submitted_at": "2099-01-01T00:00:00Z"}]
    _guard(tmp_path, *_launch())


def test_a_changes_requested_review_before_the_report_still_refuses(tmp_path, forge):
    _prior(tmp_path)
    forge["reviews"] = [{"state": "CHANGES_REQUESTED", "submitted_at": "2001-01-01T00:00:00Z"},
                        {"state": "APPROVED", "submitted_at": "2099-01-01T00:00:00Z"}]
    with pytest.raises(eph.Refused):
        _guard(tmp_path, *_launch())


def test_a_ledger_review_job_requesting_changes_since_the_report_launches(tmp_path, forge):
    _prior(tmp_path)
    eph.write(tmp_path, {"name": "eph-review-rex-3", "job": "review", "item": "it-1",
                         "repo": "acme/widget", "forge": "github", "pr": 41, "head": HEAD,
                         "state": eph.DONE, "ended_at": ENDED + 10,
                         "result": {"verdict": "request-changes", "summary": "fix"}})
    _guard(tmp_path, *_launch())


def test_despite_done_launches_and_is_recorded(tmp_path, forge):
    _prior(tmp_path)
    rec, binding = _launch()
    _guard(tmp_path, rec, binding, despite="operator wants a second pass")
    assert rec["despite_done"] == {"job": "eph-task-prior-1", "repo": "acme/widget", "pr": 41,
                                   "head": HEAD, "reason": "operator wants a second pass",
                                   "by": "sattler"}
    assert forge["reads"] == []


def test_despite_done_travels_as_a_preflight_override():
    args = SimpleNamespace(despite_done="  second pass  ")
    assert spawn_preflight.overrides(args)["done"] == "second pass"
    with pytest.raises(eph.Refused, match="--despite-done needs a nonempty REASON"):
        spawn_preflight.overrides(SimpleNamespace(despite_done=" "))


def test_spawn_parser_accepts_despite_done():
    parsed = cli.build_parser().parse_args(
        ["agent", "spawn", "--ephemeral", "--job", "task", "--item", "it-1",
         "--despite-done", "why"])
    assert parsed.despite_done == "why"


@pytest.mark.parametrize("verdict", ["blocked", "failed"])
def test_a_latest_report_that_is_not_done_launches(tmp_path, forge, verdict):
    _prior(tmp_path, name="eph-task-old-0", ended=ENDED - 100)
    _prior(tmp_path, verdict=verdict)
    _guard(tmp_path, *_launch())


def test_a_refused_launch_after_the_report_does_not_count_as_the_latest_report(tmp_path, forge):
    # The first refill attempt's refusal ends failed; the second must still refuse.
    _prior(tmp_path)
    _prior(tmp_path, name="eph-task-refused-2", verdict="failed", cause="refused",
           ended=ENDED + 50)
    with pytest.raises(eph.Refused, match="eph-task-prior-1"):
        _guard(tmp_path, *_launch())


def test_a_done_report_on_another_pr_launches(tmp_path, forge):
    _prior(tmp_path, pr=40)
    _guard(tmp_path, *_launch())


def test_reported_head_falls_back_to_the_publication_then_the_lease():
    rec = {"repo": "acme/widget", "pr": 41,
           "publication": {"verified": True, "head": NEW},
           "publication_binding": {"head": HEAD}}
    assert eph.reported_pr_head(rec) == ("acme/widget", 41, NEW)
    rec.pop("publication")
    assert eph.reported_pr_head(rec) == ("acme/widget", 41, HEAD)
    assert eph.reported_pr_head({"repo": "acme/widget"}) == ("acme/widget", None, None)
