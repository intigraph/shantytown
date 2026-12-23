"""One extra repair for a head whose repair ended without a push.

Each positive case has siblings that say no: a push, a refusal, an unread or
missing fact, an ambiguous job, a spent allowance or a condition that is gone."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from shantytown import ci_red_notify, cli, ephemeral as eph, pr_events as pe, repair_retry as rr
from test_ephemeral import store  # noqa: F401
from test_pr_events import (  # noqa: F401
    HEAD, NEWER, _ev, _publication_binding, no_discovery, offline_source_checkout)
from test_pr_state_backstop import ARMED, drain, line  # noqa: F401
from test_task_publication import git as run_git, repair  # noqa: F401

RED = _ev(reason="ci-red")
CONFLICT = line("conflict-or-behind")
STEPS = {"task": RED, "triage": CONFLICT}


@pytest.fixture(autouse=True)
def red(monkeypatch):
    """What the spawn's own done-report guard reads at the head."""
    failing = {"names": ["test"]}

    def checks(ev, api):
        if failing["names"] is None:
            raise ValueError("status coverage incomplete")
        return failing["names"]
    monkeypatch.setattr(ci_red_notify, "checks", checks)
    return failing


def seen(rec, **over):
    return {"job": rec["name"], "forge": rec.get("forge") or "github", "repo": rec["repo"], "pr": rec["pr"],
            "head": rec["head"], "at": 1.0, "state": rr.SKIPPED, **over}


def end(drain, verdict=None, cause="report", **over):
    """End the newest job the way teardown leaves it, with no push."""
    rec = max((r for r in eph.records(drain.root) if r["state"] != eph.DONE),
              key=lambda r: r["spawned_at"])
    drain.clock[0] += 10
    task = rec["job"] == "task"
    rec.update(state=eph.DONE, torn_down_at=drain.clock[0], ended_at=drain.clock[0],
               result={"verdict": verdict or ("done" if task else "diagnosed"), "summary": "no change",
                       "cause": cause, "at": drain.clock[0]})
    if task:
        rec["publication"] = {"repo": rec["repo"], "pr": rec["pr"], "head": rec["head"], "verified": True}
        rec["end_publication"] = {"state": "published", "head": rec["head"], "pr": rec["pr"]}
    else:
        rec[rr.FIELD] = seen(rec)
    for key, value in over.items():
        if value is None:
            rec.pop(key, None)
        else:
            rec[key] = value
    eph.write(drain.root, rec)
    drain.clock[0] += 3 * 3600       # past the after-report window
    return rec


def start(drain, job):
    if job == "task":
        drain.pr["auto_merge"] = ARMED
    else:
        drain.conflict()
        drain.options["conclusion"] = "success"
    assert drain(STEPS[job]) == cli.OK
    assert [r[0] for r in drain.jobs()] == [job]


def raised(drain):
    from shantytown.events import FilesEvents
    return [e for e in FilesEvents(drain.root / "events").pending("boss")
            if e.reason == "pr-event-repair-exhausted"]


@pytest.mark.parametrize("job", STEPS)
def test_a_repair_without_a_push_is_offered_once_more_then_raised_once(drain, job):
    start(drain, job)
    first = end(drain)
    # The same event twice in one file, then again after a restart.
    assert drain(STEPS[job], STEPS[job]) == cli.OK
    assert len(drain.launched) == 2
    intent = [r for r in pe._ledger(drain.root) if r.get("retry_of")]
    assert {r["retry_of"] for r in intent} == {first["name"]}
    drain(STEPS[job])
    assert len(drain.launched) == 2                       # the extra job is live
    end(drain)
    for _ in range(3):
        drain(STEPS[job])
    assert len(drain.launched) == 2
    assert len(raised(drain)) == 1


@pytest.mark.parametrize("job", STEPS)
def test_a_dry_run_starts_and_records_nothing(drain, job):
    start(drain, job)
    end(drain)
    before = pe.ledger_path(drain.root).read_text()
    drain(STEPS[job], args=("--dry-run",))
    assert len(drain.launched) == 1 and pe.ledger_path(drain.root).read_text() == before


@pytest.mark.parametrize("job", STEPS)
def test_a_lost_admission_line_does_not_renew_the_allowance(drain, job):
    start(drain, job)
    end(drain)
    drain(STEPS[job])
    path = pe.ledger_path(drain.root)
    rows = path.read_text().splitlines(keepends=True)
    assert '"admitted"' in rows[-1] and '"retry_of"' in rows[-1]
    path.write_text("".join(rows[:-1]))                   # crashed before it was written
    end(drain)
    drain(STEPS[job])
    assert len(drain.launched) == 2 and len(raised(drain)) == 1


VETOES = {
    "refused": dict(publication_refusal="policy"),
    "receipt": dict(publication_receipt_error="head differs"),
    "checkpoint": dict(branch_checkpoint={"head": NEWER}),
    "bundle": dict(repair_bundle={"head": NEWER}),
    "not-torn-down": dict(torn_down_at=None),
    "ending": dict(state=eph.ENDING),
    "no-result": dict(result=None),
    "other-event": dict(request_id="0" * 64),
    "by-hand": dict(request_id=None),
    "other-source": dict(recruit={"requester": "chaski", "source": "chaski:pr-old"}),
}
TASK_VETOES = {
    "pushed": dict(end_publication={"state": "published", "head": NEWER, "pr": 7}),
    "unread": dict(end_publication=None),
    "unpublished": dict(end_publication={"state": "unpublished", "head": HEAD, "pr": 7}),
    "uncommitted": dict(end_publication={"state": "local", "head": HEAD, "pr": 7, "uncommitted": True}),
    "receipt-elsewhere": dict(publication={"repo": "o/n", "pr": 7, "head": NEWER, "verified": True}),
}
TRIAGE_VETOES = {
    "pushed": dict(publication={"repo": "o/n", "pr": 7, "head": NEWER, "verified": True}),
    "unread": {rr.FIELD: None},
    "unproved": {rr.FIELD: dict(state="unproved")},
    "other-job": {rr.FIELD: dict(job="eph-other")},
    "other-head": {rr.FIELD: dict(head=NEWER)},
    "other-pr": {rr.FIELD: dict(pr=8)},
}


@pytest.mark.parametrize("job,name", [*[(j, n) for j in STEPS for n in VETOES],
                                      *[("task", n) for n in TASK_VETOES],
                                      *[("triage", n) for n in TRIAGE_VETOES]])
def test_missing_or_contrary_evidence_never_retries(drain, job, name):
    over = VETOES.get(name) or (TASK_VETOES if job == "task" else TRIAGE_VETOES)[name]
    start(drain, job)
    if isinstance(over.get(rr.FIELD), dict):
        rec = eph.records(drain.root)[0]
        over = {rr.FIELD: seen(rec, **over[rr.FIELD])}
    end(drain, **over)
    drain(STEPS[job])
    assert len(drain.launched) == 1 and raised(drain) == []


@pytest.mark.parametrize("job", STEPS)
def test_a_second_job_for_the_step_makes_the_match_ambiguous(drain, job):
    start(drain, job)
    rec = end(drain)
    eph.write(drain.root, dict(rec, name=rec["name"][:-6] + "abc123", request_id=None))
    drain(STEPS[job])
    assert len(drain.launched) == 1


@pytest.mark.parametrize("job", STEPS)
@pytest.mark.parametrize("change", ["green", "moved", "closed", "hold", "unknown"])
def test_the_condition_and_holds_are_read_again(drain, job, change):
    start(drain, job)
    end(drain)
    if change == "green":
        drain.options["conclusion"] = "success"
        drain.pr.update(mergeable=True, mergeable_state="clean")
    if change == "moved":
        drain.pr["head"]["sha"] = NEWER
    if change == "closed":
        drain.pr["state"] = "closed"
    if change == "hold":
        drain.pr["labels"] = [dict(name="hold")]
    if change == "unknown":
        drain.options["required"] = None
        drain.pr.update(mergeable=None, mergeable_state="unknown")
    drain(STEPS[job])
    assert len(drain.launched) == 1 and raised(drain) == []


def test_an_unarmed_pr_also_needs_its_required_check_red_now(drain):
    assert drain(RED) == cli.OK
    end(drain)
    drain.options["required"] = ["other"]
    drain(RED)
    assert len(drain.launched) == 1 and raised(drain) == []


def test_the_extra_offer_does_not_inherit_the_first_wait(drain):
    drain.pr.update(auto_merge=ARMED, labels=[dict(name="hold")])
    drain(RED)                                            # first refused here
    drain.pr["labels"] = []
    drain(RED)
    end(drain)
    drain.clock[0] += pe.PENDING_TTL_S
    drain.pr["labels"] = [dict(name="hold")]
    drain(RED)
    assert "expired" not in drain.outcomes().values()
    drain.pr["labels"] = []
    drain(RED)
    assert len(drain.launched) == 2


def test_a_blocked_task_keeps_its_hold_then_gets_its_one_retry(drain):
    start(drain, "task")
    end(drain, "blocked", end_publication={"state": "local", "head": HEAD, "pr": 7}, publication=None)
    drain.clock[0] -= 3 * 3600 - 60                       # one minute after the report
    drain(RED)
    assert len(drain.launched) == 1
    drain.clock[0] += 3 * 3600
    drain(RED)
    assert len(drain.launched) == 2


@pytest.mark.parametrize("names", [None, []])
def test_the_spawn_guard_for_a_done_report_still_applies(drain, red, names):
    start(drain, "task")
    end(drain)
    red["names"] = names
    drain(RED)
    assert len(drain.launched) == 1
    red["names"] = ["test"]
    drain(RED)
    assert len(drain.launched) == 2                       # a refusal ran nothing


def triage_record(n, verdict="blocked", **over):
    rec = {"name": f"eph-triage-{n}", "job": "triage", "forge": "github", "repo": "o/n", "pr": 7,
           "head": HEAD, "state": eph.DONE, "spawned_at": float(n), "torn_down_at": n + .5,
           "result": {"verdict": verdict, "cause": "report"},
           "recruit": {"requester": "chaski", "source": "chaski:pr-dirty"}}
    if verdict == "diagnosed":
        rec[rr.FIELD] = seen(rec)
    return {**rec, **over}


@pytest.mark.parametrize("last,capped", [
    (triage_record(4, "diagnosed"), True),
    (triage_record(4, "diagnosed", publication={"head": NEWER}), False),
    (triage_record(4, "diagnosed", recruit={"source": "chaski:pr-ci-red"}), False),
])
def test_a_completed_conflict_without_a_push_uses_the_shared_ceiling(last, capped):
    jobs = [triage_record(n) for n in (1, 2, 3)] + [last]
    assert (("o/n", 7, HEAD) in pe.blocked_triage_caps(jobs)) is capped


@pytest.mark.parametrize("earlier,want", [(2, "retry"), (3, "exhausted")])
def test_the_extra_conflict_repair_is_never_a_fourth_re_offer(earlier, want):
    ev = pe.parse(json.dumps(CONFLICT))
    jobs = [triage_record(n, request_id=ev["event_id"]) for n in range(1, earlier + 1)]
    jobs.append(triage_record(9, "diagnosed", request_id=ev["event_id"]))
    assert rr._judge(ev, None, jobs) == (want, "eph-triage-9")


def test_a_terminal_refusal_at_the_head_ends_conflict_retries():
    ev = pe.parse(json.dumps(CONFLICT))
    jobs = [triage_record(1, request_id="0" * 64, publication_refusal="policy"),
            triage_record(2, "diagnosed", request_id=ev["event_id"])]
    assert rr._judge(ev, None, jobs) is None


# ------------------------------------------------- what teardown writes down

@pytest.fixture
def checkout(repair):  # noqa: F811
    rec, head, info, run, calls, remote, base = repair
    launch = info["head"]["sha"]
    rec.update(job="triage", head=launch)
    assert run_git("-C", rec["workspace"], "checkout", "--detach", launch).returncode == 0
    return rec, head, run


def test_a_clean_unchanged_checkout_is_recorded_with_its_binding(checkout):
    rec, _, run = checkout
    assert rr.observe(rec, git=run, now=5.0) == {
        "job": rec["name"], "forge": rec.get("forge") or "github", "repo": rec["repo"], "pr": rec["pr"],
        "head": rec["head"], "at": 5.0, "state": rr.SKIPPED}


@pytest.mark.parametrize("fault", ["tracked", "untracked", "committed", "behind", "missing", "lease", "no-lease",
                                   "head-unreadable", "status-unreadable", "timeout"])
def test_any_other_checkout_is_unproved(checkout, fault, tmp_path):
    rec, head, run = checkout
    ws = Path(rec["workspace"])
    git = run
    if fault == "tracked":
        (ws / "source").write_text("changed")
    if fault == "untracked":
        (ws / "new-file").write_text("new")
    if fault == "committed":
        run_git("-C", str(ws), "checkout", "--detach", head)
    if fault == "behind":
        run_git("-C", str(ws), "checkout", "--detach", rec["head"] + "^")
        assert run_git("-C", str(ws), "rev-parse", "HEAD").stdout.strip() != rec["head"]
    if fault == "missing":
        rec["workspace"] = str(tmp_path / "gone")
    if fault == "lease":
        rec["publication_binding"] = dict(rec["publication_binding"], head="f" * 40)
    if fault == "no-lease":
        rec.pop("publication_binding")
    if fault.endswith("unreadable") or fault == "timeout":
        def git(*args):
            if fault == "timeout":
                raise subprocess.TimeoutExpired(args, 1)
            if args[2] == ("rev-parse" if fault == "head-unreadable" else "status"):
                return subprocess.CompletedProcess(args, 128, "", "fatal")
            return run(*args)
    assert rr.observe(rec, git=git)["state"] == "unproved"


@pytest.mark.parametrize("change,want", [
    ({}, "retry"),
    ({"repo": None}, None), ({"pr": None}, None), ({"head": None}, None),
    ({"repo": "o/other"}, None), ({"pr": 8}, None), ({"head": "f" * 40}, None),
])
def test_a_retry_needs_a_lease_that_names_repository_pr_and_head(checkout, change, want):
    """None deletes the field: a partial lease must not borrow it from the job."""
    rec, _, run = checkout
    ev = pe.parse(json.dumps(CONFLICT))
    lease = {"repo": ev["repo"], "pr": ev["pr"], "branch": "fix", "head": rec["head"], **change}
    ev["head"] = rec["head"]
    rec = triage_record(1, "diagnosed", request_id=ev["event_id"], head=rec["head"], workspace=rec["workspace"],
                        publication_binding={k: v for k, v in lease.items() if v is not None})
    rec[rr.FIELD] = rr.observe(rec, git=run)
    assert rec[rr.FIELD]["state"] == (rr.SKIPPED if want else "unproved")
    assert rr._judge(ev, None, [rec]) == (want and (want, rec["name"]))


@pytest.mark.parametrize("over", [dict(job="task"), dict(job="review"), dict(pr=None)])
def test_only_pr_triage_is_observed(checkout, over):
    rec, _, run = checkout
    assert rr.observe({**rec, **over}, git=run) is None


def test_teardown_records_before_disposal_and_a_replay_keeps_it(drain, monkeypatch):
    start(drain, "triage")
    rec = eph.records(drain.root)[0]
    answers = [seen(rec), seen(rec, state="unproved")]
    monkeypatch.setattr(rr, "observe", lambda *a, **k: answers.pop(0))
    disposed = []

    def interrupted(root, name, snapshot, *, git):
        disposed.append(eph.read(root, name)[rr.FIELD]["state"])
        if len(disposed) == 1:
            raise OSError("host went down")
        return {}
    monkeypatch.setattr(eph, "_teardown_io", interrupted)
    with pytest.raises(OSError):
        eph.teardown(drain.root, rec["name"], kill_session=lambda s: None)
    eph.teardown(drain.root, rec["name"], kill_session=lambda s: None)
    assert disposed == [rr.SKIPPED, rr.SKIPPED] and len(answers) == 1
    assert eph.read(drain.root, rec["name"])[rr.FIELD]["state"] == rr.SKIPPED


def test_a_finished_record_is_never_backfilled(drain, monkeypatch):
    start(drain, "triage")
    rec = end(drain, **{rr.FIELD: None})
    monkeypatch.setattr(eph, "_teardown_io", lambda *a, **k: {})
    eph.teardown(drain.root, rec["name"], kill_session=lambda s: None)
    assert rr.FIELD not in eph.read(drain.root, rec["name"])
