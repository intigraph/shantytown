"""Chaski's PR state backstop lines, and repair of armed PRs that cannot land.

Every positive case has a sibling saying no: a resolved condition, a moved
head, a hold, a queue entry, an unread fact or an already settled step."""
from __future__ import annotations

from datetime import datetime, timezone
import json

import pytest

from shantytown import cli, ephemeral as eph, pr_events as pe, pr_state_backstop as backstop
from shantytown import pr_triage
from forge_fixtures import FORGEJO
from test_ephemeral import _st, store  # noqa: F401
from test_pr_events import (  # noqa: F401
    HEAD, NEWER, _ev, _publication_binding, _write, no_discovery, offline_source_checkout)
from test_pr_triage import _Inbox, forge, info, queue_answer

NOW = datetime(2026, 12, 23, 18, 30, tzinfo=timezone.utc).timestamp()
ARMED = {"merge_method": "squash"}

# Produced by running the emitter's own action_of() at the commit this intake
# was written against. A drift on either side fails here, not in a deployment.
PRODUCER_IDS = {
    ("github", "ci-red"): "2b54819fb07b635cd55a3dc8207705fc1489907edf3b3d8df26861057e122269",
    ("github", "conflict-or-behind"): "8ae7d6bf553796039b060d895ca3b427246dd24511bab496b12988b86e61d6f6",
    ("github", "unarmed"): "1d08465f733e4facb6a60e137fc3de1f79e79dc63a60d12bc3bafe53329351b3",
    ("github", "unreviewed"): "740edf82538be8275af5b264cef814c19600814b98bcbae6077534021232eae4",
    ("github", "held"): "de399f87fb8806e69bbc3fc4b444526aff6da289cf31bda11e4c06cfa1782075",
    ("forgejo", "ci-red"): "22a6c23748e30a8f02183cbc3a8830784078074a1b8523c70fe8b4436ff890b3",
    ("forgejo", "conflict-or-behind"): "389cc02b0f578de11e67021aae56f0ad6e83c9dd63865ddbc2422779ac6be9c9",
    ("forgejo", "unarmed"): "6cb7a421a511b8bc6a090dd04b3a2d5fa538070d96315b31d2073db18129f8fe",
    ("forgejo", "unreviewed"): "1cbd4a0393baf8a20ed285f2369c33a1dacbf142db5c4563d06f70211440b612",
    ("forgejo", "held"): "f945eb728e43f38990b907bcaef8c64eae9112a34b35b48b90650174f3990394",
}
ACTIONS = {"ci-red": ("task", "fix"), "conflict-or-behind": ("task", "rebase"),
           "unarmed": ("arm", "arm"), "unreviewed": ("review", "review"), "held": (None, "hold-notice"),
           "draft-or-stale": ("task", "finish-or-close")}


def line(cls="ci-red", forge="github", head=HEAD, pr=7, day="2026-12-23", **over):
    job, action = ACTIONS[cls]
    ev = {"action": action, "class": cls, "condition": "pr_state_backstop", "forge": forge,
          "head": head, "item": "it-1", "job": job, "mode": "tick",
          "observed_at": f"{day}T18:00:00Z", "pr": pr, "reason": f"pr-state-{cls}", "repo": "o/n",
          "event_id": backstop.producer_id(forge, "o/n", pr, day if cls == "held" else head, cls)}
    if cls == "held":
        ev.update(held_by="label:hold", day=day)
    if cls == "unarmed":
        ev.update(lane=backstop.LANES[forge], diff_bound=False)
    return {**ev, **over}


def parse(ev):
    return pe.parse(json.dumps(ev))


# ---------------------------------------------------------------- the contract

@pytest.mark.parametrize("forge_name,cls", PRODUCER_IDS)
def test_the_producers_own_ids_parse(forge_name, cls):
    ev = line(cls, forge_name)
    assert ev["event_id"] == PRODUCER_IDS[forge_name, cls]
    got = parse(ev)
    assert got["producer_event_id"] == ev["event_id"] and got["backstop"] == cls
    assert got["head"] == HEAD and got.get("forge", "github") == forge_name


@pytest.mark.parametrize("forge_name,cls,job,reason", [
    ("github", "ci-red", "task", "ci-red"),
    ("github", "conflict-or-behind", "triage", "pr-dirty"),
    ("github", "unreviewed", "review", "new-head-unreviewed"),
    ("github", "unarmed", "auto-merge", "review-satisfied"),
    ("forgejo", "ci-red", "task", "ci-red"),
    ("forgejo", "conflict-or-behind", "triage", "pr-dirty"),
    ("forgejo", "unreviewed", "review", "new-head-unreviewed"),
    ("forgejo", "unarmed", "merge", "ci-green"),
])
def test_an_action_shares_the_key_of_the_lifecycle_step_it_repeats(forge_name, cls, job, reason):
    over = {"forge": "forgejo"} if forge_name == FORGEJO else {}
    lifecycle = parse(_ev(job=job, reason=reason, **over))
    got = parse(line(cls, forge_name))
    assert (got["event_id"], got["job"], got["reason"]) == (lifecycle["event_id"], job, reason)
    # Its own key is separate, so settling it cannot settle the shared step.
    assert got["backstop_id"] not in (got["event_id"], got["producer_event_id"])


@pytest.mark.parametrize("bad", [
    dict(event_id="c" * 64), dict(head=NEWER), dict(head="abc"), dict(pr=True), dict(pr=0), dict(pr=8),
    dict(repo="o/m"), dict(repo="../n"), dict(repo="o"), dict(forge="gitlab"), dict(forge=None), dict(forge=["github"]),
    dict(condition="other"), dict(reason="pr-state-held"), dict(reason="ci-red"), dict(job="review"),
    dict(job=None), dict(action="rebase"), dict(mode="other"), dict(item="-x"),
    dict(observed_at="yesterday"), dict(observed_at="2026-12-23T18:00:00+00:00"),
    dict(extra=1), {"class": "unknown"}, {"class": "unreviewed"}, {"class": ["ci-red"]},
])
def test_a_malformed_action_is_refused(bad):
    with pytest.raises(ValueError):
        parse(line() | bad)


@pytest.mark.parametrize("cls,bad", [
    ("held", dict(held_by="")), ("held", dict(held_by=None)), ("held", dict(held_by="a\nb")),
    ("held", dict(held_by="x" * 129)), ("held", dict(day="2026-12-22")), ("held", dict(job="task")),
    ("unarmed", dict(lane="pr-risk-merge")), ("unarmed", dict(diff_bound="no")),
])
def test_a_malformed_notice_or_arm_is_refused(cls, bad):
    with pytest.raises(ValueError):
        parse(line(cls) | bad)


def test_missing_and_duplicate_fields_are_refused():
    for field in line():
        with pytest.raises(ValueError):
            parse({k: v for k, v in line().items() if k != field})
    with pytest.raises(ValueError, match="duplicate"):
        pe.parse(json.dumps(line())[:-1] + ', "pr": 7}')


def test_the_backstop_never_recruits_a_second_finisher():
    with pytest.raises(ValueError, match="not admitted"):
        parse(line("draft-or-stale"))


@pytest.mark.parametrize("forge_name", ["github", "forgejo"])
def test_a_ci_red_task_may_name_its_failing_checks(forge_name):
    """These lines were refused as "triage failing checks are invalid"."""
    over = {"forge": "forgejo"} if forge_name == FORGEJO else {}
    ev = _ev(reason="ci-red", failing=["check:test"], **over)
    assert parse(ev)["failing"] == ["check:test"]
    # The names are evidence, not identity: one task per head, listed or not.
    assert parse(ev)["event_id"] == parse(_ev(reason="ci-red", **over))["event_id"]


@pytest.mark.parametrize("over", [
    dict(failing=[]), dict(failing="check:test"), dict(failing=[""]), dict(failing=["a\nb"]),
    dict(failing=["x"] * 102), dict(failing=["check:test"], reason="changes-requested"),
])
def test_a_bad_failing_list_is_still_refused(over):
    with pytest.raises(ValueError, match="failing checks are invalid"):
        parse(_ev(**{"reason": "ci-red", **over}))


# ------------------------------------------------------------- fresh evidence

@pytest.mark.parametrize("facts,forge_name,want", [
    (dict(mergeable_state="dirty", mergeable=False), "github", True),
    (dict(mergeable_state="dirty"), "github", True),
    (dict(mergeable_state="dirty", mergeable=True), "github", None),
    (dict(mergeable_state="behind", mergeable=True), "github", False),
    (dict(mergeable_state="blocked", mergeable=True), "github", False),
    (dict(mergeable_state="unknown", mergeable=None), "github", None),
    (dict(), "github", None),
    (dict(mergeable=False), "forgejo", True),
    (dict(mergeable=True), "forgejo", False),
    (dict(), "forgejo", None),
])
def test_only_a_decided_conflict_is_a_conflict(facts, forge_name, want):
    assert pr_triage.conflicted(facts, forge=forge_name) is want


@pytest.mark.parametrize("second,contested", [
    (dict(id=50, status="completed", conclusion="success"), True),
    (dict(id=50, status="in_progress", conclusion=None), True),
    (dict(id=50, status="completed", conclusion="failure"), False),
    (dict(id=40, status="completed", conclusion="success"), False),
])
def test_a_newer_run_of_a_failing_check_contests_it(second, contested):
    rows = [dict(id=41, name="test", head_sha=HEAD, status="completed", conclusion="failure"),
            dict(name="test", head_sha=HEAD, **second)]
    gh = lambda path: (dict(state="pending") if path.endswith("/status")
                       else dict(total_count=2, check_runs=rows))
    assert pr_triage.failing_checks("o/n", 7, HEAD, gh=gh) == (
        ["check:test"], {"check:test"} if contested else set())


# ------------------------------------------------------------------ the drain

class Drain:
    """One offline drain setup over a mutable PR."""

    def __init__(self, store, tmp_path, monkeypatch):
        self.root, self.panes, self.launched = store
        self.pr = info(mergeable=True)
        self.path = tmp_path / "events.jsonl"
        self.options = dict(conclusion="failure", required=["test"])
        self.inbox = _Inbox()
        self.monkeypatch = monkeypatch
        self.clock = [NOW]
        self.reads = []
        monkeypatch.setattr(cli.time, "time", lambda: self.clock[0])
        monkeypatch.setattr(cli, "_inbox", lambda a, default=None: self.inbox)

    def __call__(self, *events, args=()):
        _write(self.path, *events)
        self.monkeypatch.setattr(cli, "_gh_json", forge(self.pr, reads=self.reads, **self.options))
        return _st(self.root, "--drain-events", str(self.path), *args)

    def conflict(self):
        self.pr.update(mergeable=False, mergeable_state="dirty")

    def jobs(self):
        return [(r["job"], r["pr"], r["head"]) for r in eph.records(self.root)]

    def outcomes(self):
        return {eid: row["outcome"] for eid, row in pe.settled(self.root).items()}

    def end_jobs(self):
        for rec in eph.records(self.root):
            eph.write(self.root, dict(rec, state=eph.DONE))


@pytest.fixture
def drain(store, tmp_path, monkeypatch):  # noqa: F811
    return Drain(store, tmp_path, monkeypatch)


TASK = parse(_ev(reason="ci-red"))
OFFERS = {"lifecycle": _ev(reason="ci-red"), "backstop": line()}


@pytest.mark.parametrize("source", OFFERS)
def test_an_armed_pr_red_on_a_required_check_gets_its_fix_task_once(drain, capsys, source):
    """The emitter's ci-red task carries no failing list, so the drain read
    "nothing red" and held every armed one: 19 holds on 14 PRs in one week."""
    drain.pr["auto_merge"] = ARMED
    assert drain(OFFERS[source]) == cli.OK
    assert drain.jobs() == [("task", 7, HEAD)] and len(drain.launched) == 1
    assert "red on required test; auto-merge cannot fire" in capsys.readouterr().out
    assert drain.outcomes()[TASK["event_id"]] == "admitted"
    # A restart, the other producer's line for the same step, and an ended job.
    drain.end_jobs()
    assert drain(*OFFERS.values()) == cli.OK
    assert len(drain.launched) == 1


@pytest.mark.parametrize("source", OFFERS)
@pytest.mark.parametrize("options", [
    dict(conclusion="failure", required=["other"]),     # red, but not required
    dict(conclusion="success", required=["test"]),      # rerun went green
    dict(conclusion=None, required=["test"]),           # still running
    dict(conclusion="failure", required=[]),            # auto-merge can fire on this red
])
def test_an_armed_pr_without_a_required_failure_launches_nothing(drain, source, options):
    drain.pr["auto_merge"] = ARMED
    drain.options = options
    # The producer's own list never stands in for a fresh read.
    offer = OFFERS[source] if source == "backstop" else dict(OFFERS[source], failing=["check:test"])
    assert drain(offer) == cli.OK
    assert drain.launched == []
    key, outcome = ((TASK["event_id"], "held") if source == "lifecycle"
                    else (parse(line())["backstop_id"], "superseded"))
    assert drain.outcomes() == {key: outcome}


@pytest.mark.parametrize("fault", ["requirement", "checks", "contested", "queue", "queued", "hold",
                                   "fork", "outside"])
@pytest.mark.parametrize("source", OFFERS)
def test_an_armed_red_pr_waits_on_an_unread_fact_or_a_hold(drain, source, fault, monkeypatch):
    drain.pr["auto_merge"] = ARMED
    if fault == "requirement":
        drain.options["required"] = None
    if fault == "checks":
        monkeypatch.setattr(pr_triage, "failing_checks", lambda *a, **k: (_ for _ in ()).throw(
            ValueError("incomplete")))
    if fault == "contested":
        monkeypatch.setattr(pr_triage, "failing_checks",
                            lambda *a, **k: (["check:test"], {"check:test"}))
    if fault == "queue":
        drain.options["queue"] = RuntimeError("offline")
    if fault == "queued":
        drain.options["queue"] = queue_answer(drain.pr, queued=True, state="AWAITING_CHECKS")
    if fault == "hold":
        drain.pr["labels"] = [dict(name="hold")]
    if fault == "fork":
        drain.pr["head"]["repo"] = dict(full_name="elsewhere/n")
    if fault == "outside":
        drain.pr["author_association"] = "CONTRIBUTOR"
    assert drain(OFFERS[source]) == cli.CANNOT_TELL
    assert drain.launched == [] and drain.outcomes() == {}


def test_a_lifted_hold_admits_the_same_head(drain):
    drain.pr.update(auto_merge=ARMED, labels=[dict(name="hold")])
    assert drain(line()) == cli.CANNOT_TELL
    drain.pr["labels"] = []
    assert drain(line()) == cli.OK
    assert len(drain.launched) == 1


@pytest.mark.parametrize("armed", [None, ARMED])
def test_a_conflicting_head_gets_one_repair_job(drain, armed):
    drain.pr["auto_merge"] = armed
    drain.conflict()
    drain.options["conclusion"] = "success"
    assert drain(line("conflict-or-behind")) == cli.OK
    assert drain.jobs() == [("triage", 7, HEAD)]
    drain.end_jobs()
    assert drain(line("conflict-or-behind")) == cli.OK
    assert len(drain.launched) == 1


@pytest.mark.parametrize("facts,rc,outcome", [
    (dict(mergeable=True, mergeable_state="behind"), cli.OK, "superseded"),
    (dict(mergeable=True, mergeable_state="clean"), cli.OK, "superseded"),
    (dict(mergeable=None, mergeable_state="unknown"), cli.CANNOT_TELL, None),
])
def test_an_unproved_conflict_launches_nothing(drain, facts, rc, outcome):
    drain.pr.update(facts, auto_merge=ARMED)
    assert drain(line("conflict-or-behind")) == rc
    assert drain.launched == []
    assert set(drain.outcomes().values()) == ({outcome} if outcome else set())


def test_a_cleared_condition_leaves_the_shared_step_open(drain):
    """The backstop's red cleared; a later change request at the same head is
    the same per-head task key and must still run."""
    drain.options["conclusion"] = "success"
    assert drain(line()) == cli.OK
    assert drain.launched == [] and TASK["event_id"] not in drain.outcomes()
    assert drain(line(), _ev(reason="changes-requested")) == cli.OK
    assert drain.jobs() == [("task", 7, HEAD)]


def test_an_unarmed_backstop_repair_needs_a_current_failure(drain):
    drain.options.update(required=[], conclusion="failure")      # no required checks: any red counts
    assert drain(line()) == cli.OK
    assert len(drain.launched) == 1


@pytest.mark.parametrize("change,detail", [
    (dict(state="closed"), "pr-closed"), (dict(merged=True), "pr-merged"),
    (dict(head=dict(sha=NEWER, ref="topic", repo=dict(full_name="o/n"))), "head moved"),
])
def test_a_moved_or_closed_pr_is_superseded(drain, change, detail):
    drain.pr.update(change, auto_merge=ARMED)
    assert drain(line()) == cli.OK
    (row,) = pe.settled(drain.root).values()
    assert drain.launched == [] and row["outcome"] == "superseded" and detail in row["detail"]


def test_an_older_heads_line_is_superseded_by_a_newer_one(drain):
    drain.pr["head"]["sha"] = NEWER
    assert drain(line(), line(head=NEWER)) == cli.OK
    assert drain.jobs() == [("task", 7, NEWER)]


def test_an_approval_or_crew_claim_still_holds_an_armed_red_pr(drain):
    drain.pr.update(auto_merge=ARMED, verdict_comments=[
        dict(author_association="MEMBER", created_at="t", body=f"APPROVE at head {HEAD}")])
    assert drain(line()) == cli.OK
    (row,) = pe.settled(drain.root).values()
    assert drain.launched == [] and row["outcome"] == "held" and "trusted APPROVE" in row["detail"]
    # Not an armed-only hold, so neither producer reopens it.
    assert drain(*OFFERS.values()) == cli.OK
    assert drain.launched == []


@pytest.mark.parametrize("job", ["task", "review"])
def test_a_live_job_on_the_pr_blocks_a_second_repair(drain, monkeypatch, job):
    monkeypatch.setattr(eph, "kick_drain", lambda root: None)
    drain.pr["auto_merge"] = ARMED
    drain.conflict()
    assert _st(drain.root, "--ephemeral", "--job", "task", "--repo", "o/n", "--pr", "7",
               "--item", "it-other") == cli.OK
    # A review does not hold its item, so only the PR itself shows the overlap.
    (rec,) = eph.records(drain.root)
    eph.write(drain.root, dict(rec, job=job))
    assert drain(line("conflict-or-behind")) == cli.CANNOT_TELL
    assert len(drain.launched) == 1 and eph.tickets(drain.root) == []


def test_over_the_cap_the_repair_queues_once(drain, monkeypatch):
    monkeypatch.setattr(eph, "kick_drain", lambda root: None)
    assert _st(drain.root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-9") == cli.OK
    drain.pr["auto_merge"] = ARMED
    for _ in range(2):
        assert drain(*OFFERS.values()) == cli.OK
    (ticket,) = eph.tickets(drain.root)
    assert (ticket["job"], ticket["pr"], ticket["head"]) == ("task", 7, HEAD)
    assert len(drain.launched) == 1


def test_a_governor_refusal_leaves_the_repair_pending(drain, monkeypatch):
    drain.pr["auto_merge"] = ARMED
    original = cli._cmd_spawn

    def refuse(a):
        return original(a) if getattr(a, "drain_events", None) else cli.REFUSED
    monkeypatch.setattr(cli, "_cmd_spawn", refuse)
    assert drain(line()) == cli.CANNOT_TELL
    assert drain.launched == [] and drain.outcomes() == {}
    monkeypatch.setattr(cli, "_cmd_spawn", original)
    assert drain(line()) == cli.OK
    assert len(drain.launched) == 1


def test_the_review_round_cap_still_applies(drain):
    for n in range(pe.MAX_REVIEW_ROUNDS):
        pe.settle(drain.root, _ev(job="review", head=str(n) * 40), "admitted", NOW)
    drain.pr["auto_merge"] = ARMED
    assert drain(line()) == cli.CANNOT_TELL
    assert drain.launched == [] and drain.outcomes()[TASK["event_id"]] == "capped"


def test_a_dry_run_launches_and_writes_nothing(drain):
    drain.pr["auto_merge"] = ARMED
    assert drain(line(), line("held", pr=8), args=("--dry-run",)) == cli.OK
    assert drain.launched == [] and drain.inbox.sent == {} and pe._ledger(drain.root) == []


# ----------------------------------------------------------- holds from before

LEGACY = pe.ARMED_HOLD


def test_a_hold_from_before_the_fix_is_judged_again_once(drain):
    drain.pr["auto_merge"] = ARMED
    drain.options["conclusion"] = "success"
    pe.settle(drain.root, TASK, "held", NOW, LEGACY)
    assert drain(_ev(reason="ci-red")) == cli.OK
    assert drain.launched == []
    rows = len(pe._ledger(drain.root))
    drain.reads.clear()
    assert drain(_ev(reason="ci-red")) == cli.OK
    assert len(pe._ledger(drain.root)) == rows and drain.reads == []


def test_a_held_red_head_from_before_the_fix_is_repaired(drain):
    drain.pr["auto_merge"] = ARMED
    pe.settle(drain.root, TASK, "held", NOW, LEGACY)
    assert drain(_ev(reason="ci-red")) == cli.OK
    assert len(drain.launched) == 1


@pytest.mark.parametrize("detail", ["trusted APPROVE at head aaaa (t)", "item it-1 is in progress under ian"])
def test_other_holds_are_never_reopened(drain, detail):
    pe.settle(drain.root, TASK, "held", NOW, detail)
    assert drain(*OFFERS.values()) == cli.OK
    assert drain.launched == []


def test_a_conflict_reopens_an_age_only_hold_at_the_same_head(drain, monkeypatch):
    """Discovery keys every non-CI repair on the head alone. An armed PR held
    as merely old then conflicted under an id that was already settled."""
    from test_pr_triage import pt
    monkeypatch.setattr(pr_triage, "discover", DISCOVER)
    assert pt is pr_triage
    drain.pr["auto_merge"] = ARMED
    drain.options["conclusion"] = "success"
    other = _ev(pr=9, item="it-9")
    pe.settle(drain.root, other, "admitted", NOW)
    assert drain(other) == cli.OK
    triage = pe.event_id("o/n", 7, HEAD, "triage")
    assert drain.launched == [] and drain.outcomes()[triage] == "held"
    drain.conflict()
    assert drain(other) == cli.OK
    assert drain.jobs() == [("triage", 7, HEAD)]


DISCOVER = pr_triage.discover


def test_a_cleared_conflict_does_not_reopen_an_age_only_hold_every_drain(drain, monkeypatch):
    monkeypatch.setattr(pr_triage, "discover", DISCOVER)
    drain.pr["auto_merge"] = ARMED
    drain.options["conclusion"] = "success"
    for _ in range(2):
        assert drain(line("conflict-or-behind")) == cli.OK
    rows = len(pe._ledger(drain.root))
    assert drain(line("conflict-or-behind")) == cli.OK
    assert drain.launched == [] and len(pe._ledger(drain.root)) == rows


# --------------------------------------------------------------- hold notices

def held(**over):
    return line("held", **over)


def test_a_hold_notice_reaches_the_lead_once_and_starts_nothing(drain, capsys):
    drain.pr["labels"] = [dict(name="hold")]
    for _ in range(3):
        assert drain(held()) == cli.OK
    ((key, (to, body, frm)),) = drain.inbox.sent.items()
    assert to == "boss" and frm == "pr-events" and len(key) <= 128
    assert "o/n#7" in body and "label:hold" in body and "hold stands" in body
    assert drain.launched == [] and eph.tickets(drain.root) == []
    assert drain.pr["labels"] == [dict(name="hold")]
    assert drain.outcomes() == {parse(held())["event_id"]: pe.NOTIFIED}
    drain.clock[0] += 86400
    assert drain(held(), held(day="2026-12-24")) == cli.OK
    assert len(drain.inbox.sent) == 2


@pytest.mark.parametrize("change,detail", [
    (dict(state="closed"), "pr-closed"), (dict(labels=[]), "label is gone"),
    (dict(head=dict(sha=NEWER, ref="topic", repo=dict(full_name="o/n"))), "head moved"),
])
def test_a_stale_hold_notice_is_not_sent(drain, change, detail):
    drain.pr.update(dict(labels=[dict(name="hold")]) | change)
    assert drain(held()) == cli.OK
    (row,) = pe.settled(drain.root).values()
    assert drain.inbox.sent == {} and row["outcome"] == "superseded" and detail in row["detail"]


def test_an_old_days_notice_is_history(drain):
    drain.pr["labels"] = [dict(name="hold")]       # still held: only the day is stale
    assert drain(held(day="2026-12-22")) == cli.OK
    assert drain.inbox.sent == {} and set(drain.outcomes().values()) == {"superseded"}


def test_an_unread_pr_sends_no_notice(drain, monkeypatch):
    drain.pr["state"] = None
    assert drain(held()) == cli.CANNOT_TELL
    assert drain.inbox.sent == {} and drain.outcomes() == {}


def test_a_lost_delivery_reply_retries_the_same_recipient_and_receipt(drain, monkeypatch):
    drain.pr["labels"] = [dict(name="hold")]
    leads = iter(["boss", "someone-else"])
    monkeypatch.setattr(cli, "_drain_event_lead", lambda a, ev: next(leads))
    deliver = drain.inbox.deliver_once

    def lost(*args, **kwargs):
        deliver(*args, **kwargs)
        raise RuntimeError("reply lost")
    drain.inbox.deliver_once = lost
    assert drain(held()) == cli.CANNOT_TELL
    drain.inbox.deliver_once = deliver
    assert drain(held()) == cli.OK
    assert [to for to, _body, _frm in drain.inbox.sent.values()] == ["boss"]


def test_a_worker_cannot_send_hold_notices(drain, monkeypatch):
    card = drain.root / "crew" / "boss.json"
    card.write_text(json.dumps(dict(json.loads(card.read_text()), role="worker")))
    assert drain(held()) == cli.CANNOT_TELL
    assert drain.inbox.sent == {} and pe._ledger(drain.root) == []


def test_a_hold_notice_parks_repairs_until_the_hold_ends(drain):
    """The producer knows holds the forge does not show, such as a listed PR."""
    drain.pr["auto_merge"] = ARMED
    notice = held(held_by="operator")
    assert drain(line(), notice) == cli.OK
    assert drain(_ev(reason="ci-red"), notice) == cli.OK
    assert drain.launched == [] and TASK["event_id"] not in drain.outcomes()
    drain.clock[0] += 86400
    assert drain(line(), notice) == cli.OK
    assert len(drain.launched) == 1


def test_a_notice_parks_repairs_named_in_another_event_file(drain):
    drain.pr["auto_merge"] = ARMED
    assert drain(held(held_by="operator")) == cli.OK
    assert drain(_ev(reason="ci-red")) == cli.OK
    assert drain.launched == []
    drain.clock[0] += 86400
    assert drain(_ev(reason="ci-red")) == cli.OK
    assert len(drain.launched) == 1


def test_a_lifted_label_does_not_wait_for_the_day_to_end(drain):
    drain.pr.update(auto_merge=ARMED, labels=[dict(name="hold")])
    assert drain(held(), _ev(reason="ci-red")) == cli.CANNOT_TELL
    assert drain.launched == [] and len(drain.inbox.sent) == 1
    drain.pr["labels"] = []
    assert drain(held(), _ev(reason="ci-red")) == cli.OK
    assert len(drain.launched) == 1


@pytest.mark.parametrize("cls,facts,states,spawns", [
    ("ci-red", dict(mergeable=True), "failure", "--job task"),
    ("ci-red", dict(mergeable=True), "success", None),
    ("conflict-or-behind", dict(mergeable=False), "success", "--job triage"),
    ("conflict-or-behind", dict(mergeable=True), "success", None),
])
def test_forgejo_proves_the_condition_through_its_own_api(drain, monkeypatch, capsys, cls, facts, states, spawns):
    drain.pr.update(facts, author_association=None)

    def api(path, *args, counted=False):
        if path == "repos/o/n/pulls/7":
            return drain.pr
        if "/statuses?" in path and counted:
            return [dict(id=1, context="test", status=states,
                         url="https://forge.example/statuses/" + HEAD)], 1
        if path == "repos/o/n/branches/main":
            return dict(name="main", protected=True, enable_status_check=True, status_check_contexts=["te*"])
        if "/comments" in path:
            return []
        raise RuntimeError("unexpected " + path)
    monkeypatch.setattr(cli, "_lifecycle_api", lambda ev: api)
    assert drain(line(cls, "forgejo"), args=("--dry-run",)) == cli.OK
    out = capsys.readouterr().out
    assert (spawns in out) if spawns else ("would spawn" not in out and "not proved" in out)


def test_a_later_action_ends_the_notices_park(drain):
    drain.pr["auto_merge"] = ARMED
    assert drain(held(held_by="operator"), line()) == cli.OK
    assert len(drain.launched) == 1


# ------------------------------------------------------- review and landing

def test_a_backstop_review_or_arm_uses_the_lifecycle_gate(drain, monkeypatch):
    from shantytown import pr_auto_merge
    monkeypatch.setattr(pr_auto_merge, "disarm", lambda *a, **k: ("unarmed", "verified"))
    monkeypatch.setitem(eph.DEFAULT_HARNESS, "review", "claude")
    armed = []

    def arm(a, repo, pr, head):
        armed.append((repo, pr, head))
        return "auto-merge", "armed"
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    drain.options["conclusion"] = "success"
    assert drain(line("unarmed")) == cli.OK
    assert armed == [("o/n", 7, HEAD)] and drain.launched == []
    assert drain(line("unarmed"), line("unreviewed", pr=7)) == cli.OK
    assert drain.jobs() == [("review", 7, HEAD)] and len(armed) == 1


def test_a_refused_arm_stays_pending(drain, monkeypatch):
    def arm(*args):
        raise eph.Refused("hold label")
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    assert drain(line("unarmed")) == cli.CANNOT_TELL
    assert drain.launched == [] and drain.outcomes() == {}
