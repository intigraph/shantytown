"""A REQUEST CHANGES on a held draft reaches the agent that can act on it.

Replayed failure: three reviews requested changes on pull requests that were
drafts under a hold. The PR lifecycle recruits no job for a draft, so no fix
round started, but the result was filed as one the lifecycle had consumed: no
event, no bundle line and no wake. The repairs waited until a person looked.
Each test drives the forge boundary, the job ledger and the delivery, and the
controls show the same fixture staying quiet where the lifecycle does act.
"""
from contextlib import closing
from types import SimpleNamespace
import json

import pytest

from forge_fixtures import FORGEJO
from test_ephemeral import NOW, _Card, _rec, _route, store  # noqa: F401
from test_pr_auto_merge import HEAD
from test_review_changes_binding import OLD, ReviewForge, a_for
from tests.test_review_followups import CHANGES, Board

from shantytown import cli, ephemeral as eph, forgejo_auth, notice_bundle, result_delivery
from shantytown.events import FilesEvents
from shantytown.job_evidence import NotWritten
from shantytown.recruit import REQUESTER
from shantytown.review_handoff import RECRUIT
from shantytown.stop_event import pending_for_stop

CARDS = {"lead": _Card("lead", "lead"), "boss": _Card("boss", "administrator"),
         "hand": _Card("hand", "worker")}


def forge(*, draft=True, labels=("hold",)):
    f = ReviewForge()
    f.info.update(draft=draft, labels=[{"name": name} for name in labels])
    return f


class Delivery:
    """Everything a result can reach, kept across repeated endings."""

    def __init__(self, root, *, up=("lead", "boss"), answer=True):
        self.root, self.answer = root, answer
        self.events, self.woke, self.evidence = FilesEvents(root / "events"), [], []
        self.cards, self.up = _route(CARDS, set(up))
        self.assignee, self.away = None, False

    def wake(self, name, text):
        self.woke.append((name, text))
        return self.answer

    def end(self, rec, verdict="request-changes", summary="1. a bug"):
        def evidence(job, body):
            if self.away:
                raise NotWritten(ConnectionError("board away"))
            self.evidence.append(body)
            return "child-1"
        return eph.finish(self.root, rec["name"], verdict, summary, "report", now=NOW,
                          persist_event=self.events.persist, comment=lambda *a: None,
                          create_evidence=evidence, schedule_teardown=lambda name: None,
                          card_of=self.cards, is_up=self.up, wake=self.wake,
                          assignee_of=lambda item: self.assignee)

    def saved(self, to=None):
        rows = [json.loads(p.read_text()) for p in self.events.root.glob("ev-*.json")]
        return [r for r in rows if to is None or r["to"] == to]


def stop(root, d, me="lead"):
    """What the stop hook of `me` shows: routine results retired, the rest drained."""
    shown = pending_for_stop(root, d.events, me, d.cards(me).role)
    return d.events.drain(me, lambda e: e.id in {x.id for x in shown})


class Stopped(BaseException):
    """The controller's pass is killed here."""


def killed(*a, **k):
    raise Stopped


def review(root, f, *, head=HEAD, **fields):
    fields.setdefault("spawned_by", "lead")
    rec = _rec(root, job="review", repo="o/n", pr=7, head=head, **fields)
    cli._spawn_request_changes(rec, head, "1. a bug", gh=f.gh, run=f.run, root=root)
    return eph.read(root, rec["name"])


def bundled(root, *agents):
    (root / "shantytown.toml").write_text(f"[notice_bundle]\nagents = {json.dumps(agents)}\n")
    (root / "items").mkdir(exist_ok=True)
    (root / "items/it-1.json").write_text(json.dumps(dict(id="it-1", priority=2, due_at=None)))


def notices(root):
    if not notice_bundle.database(root).exists():
        return []
    with closing(notice_bundle.connect(root)) as db:
        return [dict(r) for r in db.execute("SELECT * FROM notices")]


# --- the missing notice ---------------------------------------------------------

@pytest.mark.parametrize("labels", [("hold",), ("do-not-merge",), ()])
def test_changes_on_a_held_draft_reach_the_requesting_lead(tmp_path, labels):
    """With no label yet, the review's own hold parks the draft."""
    f = forge(labels=labels)
    d = Delivery(tmp_path)
    d.end(review(tmp_path, f))
    (event,) = d.saved()
    assert event["to"] == "lead" and event["delivered"]
    assert "held draft" in event["detail"] and "o/n#7" in event["detail"] and HEAD in event["detail"]
    ((name, text),) = d.woke
    assert name == "lead" and "held draft" in text and "a bug" not in text


@pytest.mark.parametrize("answer,said", [(False, "NOT delivered"), (None, "UNVERIFIED")])
def test_an_undelivered_wake_leaves_the_event_for_the_next_stop(tmp_path, answer, said):
    d = Delivery(tmp_path, answer=answer)
    rec = review(tmp_path, forge())
    _, problems = d.end(rec)
    assert any(said in p for p in problems)
    # The stop hook retires lifecycle results; this one must survive it.
    (event,) = stop(tmp_path, d)
    assert event.frm == rec["name"]
    d.end(rec)
    assert stop(tmp_path, d) == [] and len(d.saved()) == len(d.woke) == 1


def test_each_review_round_of_a_held_draft_tells_its_lead(tmp_path):
    """Two rounds at successive heads, both asked for by one lead, were both
    filed as handled. Each is its own job, so each is one notice."""
    f, d = forge(), Delivery(tmp_path, answer=False)
    for head in (OLD, HEAD):
        f.info["head"]["sha"] = head
        rec = review(tmp_path, f, head=head)
        for _ in range(2):
            d.end(rec)
        (event,) = stop(tmp_path, d)
        assert event.frm == rec["name"] and "held draft" in event.detail and head in event.detail
    assert [name for name, _ in d.woke] == ["lead", "lead"] and len(d.saved()) == 2


def test_a_review_nobody_asked_for_reaches_the_lead_that_holds_the_item(tmp_path):
    d = Delivery(tmp_path)
    d.assignee = "lead"
    d.end(review(tmp_path, forge(), spawned_by="operator"))
    (event,) = d.saved()
    assert event["to"] == "lead" and "held draft" in event["detail"] and len(d.woke) == 1


@pytest.mark.parametrize("fields,up", [
    ({}, {"boss"}),                            # the requesting lead is down
    ({"spawned_by": "gone"}, {"lead", "boss"}),  # not on the roster
    ({"spawned_by": "operator"}, {"lead", "boss"}),
    # The review that a finished held draft asked for by itself.
    ({"spawned_by": REQUESTER, "recruit": dict(RECRUIT)}, {"lead", "boss"}),
    ({"spawned_by": "boss"}, {"lead", "boss"}),
])
def test_no_live_requester_falls_back_to_the_administrator(tmp_path, fields, up):
    d = Delivery(tmp_path, up=up)
    d.end(review(tmp_path, forge(), **fields))
    (event,) = d.saved()
    assert event["to"] == "boss" and "held draft" in event["detail"]
    assert d.woke == []


@pytest.mark.parametrize("to,spawner", [("lead", "lead"), ("boss", "boss")])
def test_a_bundled_recipient_gets_one_line_and_no_second_event(tmp_path, to, spawner):
    bundled(tmp_path, "lead", "boss")
    d = Delivery(tmp_path)
    rec = review(tmp_path, forge(), spawned_by=spawner)
    for _ in range(2):
        d.end(rec)
    (row,) = notices(tmp_path)
    assert row["recipient"] == to and row["heading"] == "Needs a decision"
    assert "o/n#7" in row["line"] and "held draft" in row["line"]
    assert d.saved() == []


@pytest.mark.parametrize("answer", [True, False, None])
def test_a_repeated_ending_sends_nothing_more(tmp_path, answer):
    d = Delivery(tmp_path, answer=answer)
    f = forge()
    rec = review(tmp_path, f)
    d.end(rec)
    # The owner acts, then a reaper or a retried report ends the job again.
    f.info["draft"] = False
    cli._spawn_request_changes(eph.read(tmp_path, rec["name"]), HEAD, "1. a bug",
                               gh=f.gh, run=f.run, root=tmp_path)
    d.end(rec)
    assert len(d.saved()) == 1 and len(d.woke) == 1 and len(d.evidence) == 1
    assert eph.lifecycle_route(eph.read(tmp_path, rec["name"])) == eph.TO_LEAD


@pytest.mark.parametrize("up,to", [({"lead", "boss"}, "lead"), ({"boss"}, "boss")])
def test_the_review_cap_on_a_held_draft_is_still_one_event(tmp_path, up, to):
    for n in range(2):
        _rec(tmp_path, job="review", repo="o/n", pr=7, head=str(n) * 40, state=eph.DONE,
             result={"verdict": "request-changes", "summary": "", "cause": "report", "at": NOW})
    d = Delivery(tmp_path, up=up)
    d.end(review(tmp_path, forge()))
    (event,) = d.saved()
    assert event["to"] == to
    assert "review cap reached" in event["detail"] and "held draft" in event["detail"]


@pytest.mark.parametrize("up", [{"lead", "boss"}, {"boss"}])
def test_a_paused_requester_keeps_its_event_and_is_not_woken(tmp_path, up):
    """Pausing defers every successful job's wake by configuration, a task's as
    well. The change request follows that rule: durable, and read at a stop."""
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\npaused_agents = ["lead"]\n')
    d = Delivery(tmp_path, up=up)
    d.end(review(tmp_path, forge()))
    (event,) = d.saved()
    assert event["to"] == "lead" and not event["delivered"] and d.woke == []
    assert len(pending_for_stop(tmp_path, d.events, "lead", "lead")) == 1


# --- controls: the lifecycle keeps what it handles --------------------------------

@pytest.mark.parametrize("change", ["ready", "ready-unheld", "moved", "closed"])
def test_changes_the_lifecycle_handles_stay_quiet(tmp_path, change):
    """A hold alone does not stop the automatic fix round; a draft does. A newer
    head was pushed by someone already at work, and a closed PR needs no repair."""
    f = forge(draft=change not in ("ready", "ready-unheld"),
              labels=() if change == "ready-unheld" else ("hold",))
    if change == "moved":
        f.info["head"]["sha"] = OLD
    elif change == "closed":
        f.info["state"] = "closed"
    d = Delivery(tmp_path)
    d.end(review(tmp_path, f))
    assert d.saved() == [] and d.woke == []


def test_an_approve_or_a_failure_is_not_rerouted_by_an_earlier_reading(tmp_path):
    """The reading belongs to a change request. A job that then ended otherwise
    keeps that ending's own route."""
    rec = review(tmp_path, forge())
    assert rec["held_changes"]
    for verdict, route in (("approve", eph.LIFECYCLE), ("failed", eph.TO_ADMINISTRATOR)):
        assert eph.lifecycle_route({**rec, "result": {"verdict": verdict}}) == route


def test_labels_and_merge_state_are_only_read(tmp_path):
    f = forge()
    review(tmp_path, f)
    assert f.label_writes == [] and f.info["draft"] is True
    assert [x["name"] for x in f.info["labels"]] == ["hold"]


# --- what cannot be proved is said, never assumed handled ---------------------------

@pytest.mark.parametrize("fault", ["unreadable", "no-draft", "draft-text", "other-number",
                                   "no-head", "no-state", "labels", "not-a-pr"])
def test_an_unproved_draft_state_is_reported_as_unknown(tmp_path, fault):
    f = forge()
    changed = {"no-draft": {"draft": None}, "draft-text": {"draft": "true"},
               "other-number": {"number": 8}, "no-head": {"head": {}}, "no-state": {"state": None},
               "labels": {"labels": [{"name": None}]}}

    def gh(path):
        if path != "repos/o/n/pulls/7":
            return f.gh(path)
        if fault == "unreadable":
            raise TimeoutError
        return [] if fault == "not-a-pr" else {**f.gh(path), **changed[fault]}

    rec = _rec(tmp_path, job="review", repo="o/n", pr=7, head=HEAD, spawned_by="lead")
    eph.write(tmp_path, {**rec, "held_changes": cli._spawn_held_changes(rec, HEAD, lambda: gh)})
    d = Delivery(tmp_path)
    d.end(rec)
    (event,) = d.saved()
    assert event["to"] == "lead" and "draft state UNKNOWN" in event["detail"]


# --- the other forge and both report entrypoints ------------------------------------

@pytest.mark.parametrize("info,told", [
    (dict(draft=True, labels=[{"name": "hold"}]), True),
    (dict(draft=True, labels=[]), False),    # not held: outside this notice
    (dict(labels=[{"name": "hold"}]), False),  # an older server omits `draft`
])
def test_forgejo_held_drafts_use_the_jobs_own_forge(tmp_path, monkeypatch, info, told):
    row = dict(number=7, state="open", head={"sha": HEAD}, **info)
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: lambda path: row)
    rec = _rec(tmp_path, job="review", repo="o/n", pr=7, head=HEAD, spawned_by="lead", forge=FORGEJO)
    assert cli._spawn_request_changes(rec, HEAD, "1. a bug", root=tmp_path) == ([], "")
    d = Delivery(tmp_path)
    d.end(rec)
    assert len(d.saved("lead")) == int(told)


@pytest.mark.parametrize("draft", [True, False])
def test_an_attended_report_tells_its_requester(store, monkeypatch, draft):  # noqa: F811
    from test_ephemeral import _attended_review, _st
    root, rec = _attended_review(store, monkeypatch)
    f = forge(draft=draft)
    f.info["number"] = f.node["number"] = 3
    f.info["user"] = {"login": f.login}
    monkeypatch.setattr(cli, "_gh_json", lambda path: (
        f.info if path == "repos/o/n/pulls/3" else f.gh(path)))
    import subprocess
    real = subprocess.run
    monkeypatch.setattr("subprocess.run", lambda argv, **kw: (
        f.run(argv, **kw) if argv[0] == "gh" else real(argv, **kw)))
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a: ("", "comment posted"))
    monkeypatch.setattr(cli, "_spawn_write_verdict", lambda *a: ("signed changes", ""))
    monkeypatch.setattr(cli, "_spawn_result_evidence", lambda a: lambda job, body: "child-1")
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, actor=None: lambda item, body: None)
    _st(root, "--report", "--verdict", "request-changes", "--head", HEAD, "--summary", "1. a bug")
    saved = [json.loads(p.read_text()) for p in (root / "events").glob("ev-*.json")]
    mine = [e for e in saved if e["frm"] == rec["name"] and e["reason"] == eph.RESULT_REASON]
    assert len(mine) == int(draft)
    assert all("held draft" in e["detail"] for e in mine)


@pytest.mark.parametrize("draft", [True, False])
def test_a_reaped_mailbox_report_tells_its_requester(tmp_path, monkeypatch, draft):
    from shantytown import job_launch, job_review
    f = forge(draft=draft)
    rec = _rec(tmp_path, job="review", repo="o/n", pr=7, head=HEAD, spawned_by="lead",
               state=eph.LIVE, uid_binding={"uid": 1, "sha256": "digest"})
    result = {"verdict": "request-changes", "summary": "1. a bug", "review": {"head": HEAD}}
    d = Delivery(tmp_path)
    monkeypatch.setattr(cli, "_gh_json", f.gh)
    monkeypatch.setattr("subprocess.run", f.run)
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True))
    monkeypatch.setattr(eph, "reap", lambda *a, **kw: [])
    monkeypatch.setattr(job_launch, "poll", lambda *a: {})
    monkeypatch.setattr(job_launch, "load", lambda name: ({"uid": 1}, "digest"))
    monkeypatch.setattr(job_review, "confirmed", lambda *a: True)
    monkeypatch.setattr(eph, "apply_mailbox", lambda *a: (result, None))
    monkeypatch.setattr(cli, "_spawn_end", lambda a, name, verdict, *args, **kw: d.end(rec, verdict))
    cli._spawn_reap(a_for(tmp_path), quiet=True)
    assert eph.read(tmp_path, rec["name"])["result"]["verdict"] == "request-changes"
    assert len(d.saved("lead")) == int(draft)


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    """A Forgejo verdict that the reaper takes from its job's mailbox. Only the
    deployment's configuration names the forge and the job credential: the
    reaper's own process has neither."""
    from shantytown import job_launch, job_review, pr_preflight
    (tmp_path / "source").write_text("synthetic\n")
    (tmp_path / "shantytown.toml").write_text(f"""
[env]
SHANTY_FORGE_URL = "https://forge.example"
[[credentials]]
name = "SHANTY_FORGE_TOKEN_FILE"
source = "file:{tmp_path / 'source'}"
deliver = "file"
to = ["jobs"]
""")
    row = dict(number=7, state="open", draft=True, labels=[{"name": "hold"}], head={"sha": HEAD})
    rec = _rec(tmp_path, job="review", repo="o/n", pr=7, head=HEAD, spawned_by="lead",
               forge=FORGEJO, state=eph.LIVE, uid_binding={"uid": 1, "sha256": "digest"})
    result = {"verdict": "request-changes", "summary": "1. a bug", "review": {"head": HEAD}}
    d = Delivery(tmp_path)

    def read(api, path):
        assert (api.host, path) == ("forge.example", "repos/o/n/pulls/7")
        assert forgejo_auth.token(api.environ) == "synthetic"
        return row

    monkeypatch.setattr(pr_preflight.ForgejoAPI, "__call__", read)
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True))
    monkeypatch.setattr(eph, "reap", lambda *a, **kw: [])
    monkeypatch.setattr(job_launch, "poll", lambda *a: {})
    monkeypatch.setattr(job_launch, "load", lambda name: ({"uid": 1}, "digest"))
    monkeypatch.setattr(job_review, "confirmed", lambda *a: True)
    monkeypatch.setattr(eph, "apply_mailbox", lambda *a: (result, None))
    monkeypatch.setattr(cli, "_spawn_end", lambda a, name, verdict, *args, **kw: d.end(rec, verdict))

    def reap():
        cli._spawn_reap(a_for(tmp_path), quiet=True)
        assert eph.read(tmp_path, rec["name"])["result"]["verdict"] == "request-changes"
    return SimpleNamespace(reap=reap, row=row, d=d)


def test_a_reaped_forgejo_verdict_on_a_held_draft_says_so_once(mailbox):
    for _ in range(2):
        mailbox.reap()
    (event,) = mailbox.d.saved()
    assert event["to"] == "lead" and "held draft" in event["detail"]
    assert len(mailbox.d.woke) == 1


def test_a_reaped_forgejo_verdict_on_a_ready_pr_stays_quiet(mailbox):
    mailbox.row["draft"] = False
    mailbox.reap()
    assert mailbox.d.saved() == [] and mailbox.d.woke == []


def test_a_reaped_forgejo_verdict_without_its_credential_is_unknown(mailbox, tmp_path):
    (tmp_path / "source").unlink()
    mailbox.reap()
    (event,) = mailbox.d.saved()
    assert event["to"] == "lead" and "draft state UNKNOWN" in event["detail"]


# --- a job process that may not call the forge ----------------------------------------

@pytest.fixture
def queued(tmp_path, monkeypatch):
    """A Forgejo review that reported while the controller owns the forge calls."""
    row = dict(number=7, state="open", draft=True, labels=[{"name": "hold"}], head={"sha": HEAD})
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: pytest.fail("job reached the forge"))

    def start(up=("lead", "boss"), summary="1. a bug", away=False, **fields):
        rec = _rec(tmp_path, job="review", repo="o/n", pr=7, head=HEAD, forge=FORGEJO,
                   **{"spawned_by": "lead", **fields})
        assert cli._spawn_request_changes(rec, HEAD, "1. a bug", root=tmp_path,
                                          controller_reads=True) == ([], "")
        d = Delivery(tmp_path, up=up)
        d.away = away
        d.end(rec, summary=summary)
        eph.write(tmp_path, {**eph.read(tmp_path, rec["name"]), "state": eph.DONE})
        monkeypatch.setattr(cli, "_spawn_result_route", lambda a, panes: (d.cards, d.up, d.wake))
        return rec, d

    def sweep(read=lambda path: row):
        monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg: read)
        return cli._spawn_tell_queued_held_changes(a_for(tmp_path), None, None)
    return SimpleNamespace(start=start, sweep=sweep, row=row)


def unread(path):
    raise TimeoutError


@pytest.mark.parametrize("read,note", [(None, "held draft"), (unread, "draft state UNKNOWN")])
def test_the_controller_reads_and_tells_once(tmp_path, queued, read, note):
    rec, d = queued.start()
    assert d.saved() == [] and d.woke == []     # the job's own ending says nothing yet
    for _ in range(2):
        assert (queued.sweep(read) if read else queued.sweep()) == []
    (event,) = d.saved()
    assert event["to"] == "lead" and note in event["detail"]
    assert len(d.woke) == 1 and len(d.evidence) == 1


def test_the_controller_waits_for_the_jobs_own_ending(tmp_path, queued):
    rec, d = queued.start()
    eph.write(tmp_path, {**eph.read(tmp_path, rec["name"]), "state": eph.ENDING})
    assert queued.sweep(lambda path: pytest.fail("read too early")) == [] and d.saved() == []
    eph.write(tmp_path, {**eph.read(tmp_path, rec["name"]), "state": eph.DONE})
    queued.sweep()
    assert len(d.saved()) == 1


def test_a_stopped_pass_repeats_nothing(tmp_path, queued, monkeypatch):
    rec, d = queued.start()
    real = cli._spawn_record_landing
    monkeypatch.setattr(cli, "_spawn_record_landing", lambda *a, **k: None)
    queued.sweep()
    monkeypatch.setattr(cli, "_spawn_record_landing", real)
    queued.sweep()
    assert len(d.saved()) == 1 and len(d.woke) == 1
    assert eph.read(tmp_path, rec["name"])["held_changes"] == eph.HELD_DRAFT


def test_the_controller_keeps_a_handled_change_request_quiet(tmp_path, queued):
    rec, d = queued.start()
    queued.row["draft"] = False
    assert queued.sweep() == [] and d.saved() == [] and d.woke == []
    assert eph.read(tmp_path, rec["name"])["held_changes"] is None


def test_a_result_already_told_is_not_told_again(tmp_path, queued):
    """A refused fix round reached the lead when the job ended."""
    _rec_, d = queued.start(lifecycle_refusal="refused")
    assert len(d.saved()) == 1 and len(d.woke) == 1
    assert queued.sweep() == []
    assert len(d.saved()) == 1 and len(d.woke) == 1


# The roster at the ending and at the sweep can differ. Only a recorded delivery
# says who was told: reading the roster again lost a notice, or sent a second one.
EVERYONE, NO_WORKER = ("lead", "boss", "hand"), ("lead", "boss")


@pytest.mark.parametrize("agents", [(), ("lead", "boss", "hand")])
@pytest.mark.parametrize("ending,sweep,to", [
    (NO_WORKER, EVERYONE, "hand"),       # back before the sweep: was never told
    (NO_WORKER, NO_WORKER, "boss"),
    (EVERYONE, NO_WORKER, "hand"),       # told at the ending, then gone
    (EVERYONE, EVERYONE, "hand"),
])
def test_a_worker_requester_is_told_once_whenever_it_is_up(tmp_path, queued, agents, ending, sweep, to):
    if agents:
        bundled(tmp_path, *agents)
    _rec_, d = queued.start(up=ending, spawned_by="hand")
    d.cards, d.up = _route(CARDS, set(sweep))
    for _ in range(3):
        assert queued.sweep() == []
    told = [n["recipient"] for n in notices(tmp_path)] if agents else [e["to"] for e in d.saved()]
    assert told == [to]
    assert bool(d.saved()) != bool(agents)


def test_a_lost_notice_is_sent_by_a_later_pass(tmp_path, queued, monkeypatch):
    rec, d = queued.start()

    def full(*a, **k):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(FilesEvents, "persist", full)
        assert any("NOT written" in p for p in queued.sweep())
    assert d.saved() == [] and eph.read(tmp_path, rec["name"])["held_changes"] == eph.HELD_QUEUED
    for _ in range(2):
        queued.sweep()
    (event,) = d.saved()
    assert event["to"] == "lead" and "held draft" in event["detail"] and len(d.woke) == 1


def test_an_unreadable_delivery_record_is_reported_and_read_again(tmp_path, queued):
    """Neither answer is assumed: a guess loses the notice or repeats it."""
    _rec_, d = queued.start()
    notice_bundle.database(tmp_path).write_text("not a database, and long enough to be read as one" * 9)
    assert any("unproved" in p for p in queued.sweep()) and d.saved() == []
    notice_bundle.database(tmp_path).unlink()
    assert queued.sweep() == [] and len(d.saved()) == 1


def test_a_pass_stopped_before_its_wake_is_finished_once(tmp_path, queued, monkeypatch):
    """The event is out, but an idle lead reaches no stop that would read it."""
    _rec_, d = queued.start()
    with monkeypatch.context() as m:
        m.setattr(eph, "claim_wake", killed)
        with pytest.raises(Stopped):
            queued.sweep()
    assert len(d.saved()) == 1 and d.woke == []
    for _ in range(2):
        assert queued.sweep() == []
    assert len(d.saved()) == 1 and [name for name, _ in d.woke] == ["lead"]


# The event is out before the ledger holds the reading it was sent on. A lead
# that stopped in between had its notice retired as a routine result: nobody saw
# it, and the next pass found it delivered and sent nothing.

@pytest.mark.parametrize("read,note", [(None, "held draft"), (unread, "draft state UNKNOWN")])
@pytest.mark.parametrize("where", ["claim_wake", "wake"])
def test_a_lead_that_stops_after_a_stopped_pass_sees_the_notice_once(
        tmp_path, queued, monkeypatch, where, read, note):
    """Killed before the wake was claimed, and after that but before it was sent."""
    rec, d = queued.start()
    reading = [read] if read else []
    with monkeypatch.context() as m:
        m.setattr(*((eph, "claim_wake") if where == "claim_wake" else (d, "wake")), killed)
        with pytest.raises(Stopped):
            queued.sweep(*reading)
    assert eph.read(tmp_path, rec["name"])["held_changes"] == eph.HELD_QUEUED
    (event,) = stop(tmp_path, d)
    assert event.frm == rec["name"] and note in event.detail
    for _ in range(2):
        assert queued.sweep(*reading) == [] and stop(tmp_path, d) == []
    assert len(d.saved()) == 1 and d.woke == []     # seen at the stop: no wake on top
    assert eph.read(tmp_path, rec["name"])["held_changes"] in (eph.HELD_DRAFT, eph.HELD_UNKNOWN)


@pytest.mark.parametrize("answer", [True, False, None])
def test_a_lead_that_stops_before_the_reading_is_saved_loses_nothing(
        tmp_path, queued, monkeypatch, answer):
    """No crash here: the lead's stop runs between the wake and the ledger write."""
    rec, d = queued.start()
    d.answer, shown, save = answer, [], cli._spawn_record_landing

    def stop_then_save(*a, **k):
        shown.extend(stop(tmp_path, d))
        return save(*a, **k)
    with monkeypatch.context() as m:
        m.setattr(cli, "_spawn_record_landing", stop_then_save)
        queued.sweep()
    # A confirmed wake is the delivery; any other answer leaves it to the stop.
    assert [e.frm for e in shown] == ([] if answer else [rec["name"]])
    for _ in range(2):
        assert queued.sweep() == [] and stop(tmp_path, d) == []
    assert len(d.saved()) == len(d.woke) == 1


@pytest.mark.parametrize("answer", [False, None])
def test_an_unconfirmed_queued_notice_waits_for_a_later_stop(tmp_path, queued, answer):
    rec, d = queued.start()
    d.answer = answer
    for _ in range(2):
        queued.sweep()
    (event,) = stop(tmp_path, d)
    assert event.frm == rec["name"] and stop(tmp_path, d) == []
    assert len(d.saved()) == len(d.woke) == 1


def test_a_notice_overtaken_by_the_lifecycle_is_retired(tmp_path, queued, monkeypatch):
    """The draft was finished before the next pass, so the fix round starts and
    the notice asks for nothing any more."""
    _rec_, d = queued.start()
    with monkeypatch.context() as m:
        m.setattr(eph, "claim_wake", killed)
        with pytest.raises(Stopped):
            queued.sweep()
    queued.row["draft"] = False
    assert queued.sweep() == []
    assert stop(tmp_path, d) == [] and d.woke == []


@pytest.mark.parametrize("spawner", ["boss", "lead"])
def test_a_repeated_pass_wakes_neither_the_administrator_nor_a_paused_lead(
        tmp_path, queued, monkeypatch, spawner):
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\npaused_agents = ["lead"]\n')
    _rec_, d = queued.start(spawned_by=spawner)
    with monkeypatch.context() as m:
        m.setattr(cli, "_spawn_record_landing", lambda *a, **k: None)
        queued.sweep()
    queued.sweep()
    assert len(d.saved(spawner)) == len(d.saved()) == 1 and d.woke == []


def test_a_changed_reading_after_a_stopped_pass_adds_no_second_line(tmp_path, queued, monkeypatch):
    """A bundle line is keyed by its text, so that key alone stops no repeat."""
    bundled(tmp_path, "lead", "boss")
    _rec_, d = queued.start()
    with monkeypatch.context() as m:
        m.setattr(cli, "_spawn_record_landing", lambda *a, **k: None)
        queued.sweep()
    queued.sweep(unread)
    (row,) = notices(tmp_path)
    assert "held draft" in row["line"] and d.saved() == []


def test_overlapping_passes_tell_once(tmp_path, queued):
    """Both see the record queued; the second to deliver finds it settled."""
    bundled(tmp_path, "lead", "boss")
    rec, _ = queued.start()

    def overlapped(path):
        queued.sweep()
        raise TimeoutError
    queued.sweep(overlapped)
    (row,) = notices(tmp_path)
    assert "held draft" in row["line"]
    assert eph.read(tmp_path, rec["name"])["held_changes"] == eph.HELD_DRAFT


def test_one_bad_record_does_not_stop_the_others(tmp_path, queued):
    first, d = queued.start()
    second, _ = queued.start()
    eph.write(tmp_path, {**eph.read(tmp_path, first["name"]), "pr": "seven"})
    queued.sweep()
    told = {e["frm"]: e["detail"] for e in d.saved()}
    assert "UNKNOWN" in told[first["name"]] and "held draft" in told[second["name"]]


def test_the_reap_pass_runs_the_queued_reading(tmp_path, queued, monkeypatch):
    rec, d = queued.start()
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True))
    monkeypatch.setattr(eph, "reap", lambda *a, **kw: [])
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg: lambda path: queued.row)
    cli._spawn_reap(a_for(tmp_path), quiet=True)
    assert len(d.saved("lead")) == 1


def test_a_queued_reading_keeps_the_record_hot(tmp_path, queued):
    """The reap pass reads hot records only: an archived one is never told."""
    from shantytown import ephemeral_archive as archive
    rec, d = queued.start()
    later = NOW + 10 * archive.ARCHIVE_AFTER_S
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), later) == \
        "held draft notice pending"
    queued.sweep()
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), later) != \
        "held draft notice pending"


def test_one_review_can_owe_a_notice_and_a_filing(tmp_path, queued, monkeypatch):
    """The reap pass owes this record two things, and either one keeps it hot. With
    the board down the notice still goes out, and the later filing repeats none."""
    from shantytown import ephemeral_archive as archive
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nreview_handoff = true\n")
    rec, d = queued.start(summary=CHANGES, review_scope="Save safely", tagged_followups=True,
                          reviewed_head=HEAD)
    eph.bind_review_target(tmp_path, rec)
    board = Board()
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True))
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg: lambda path: queued.row)
    monkeypatch.setattr(cli, "_tracker", lambda *a, **k: board)
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: pytest.fail("a job was asked for"))

    def state():
        now = eph.read(tmp_path, rec["name"])
        return (now["held_changes"], now["followup_filing"]["state"],
                archive.keep_reason(tmp_path, now, NOW + 10 * archive.ARCHIVE_AFTER_S))

    assert state() == (eph.HELD_QUEUED, "pending", "held draft notice pending")
    board.reads_left = 0
    cli._spawn_reap(a_for(tmp_path), quiet=True)
    assert state() == (eph.HELD_DRAFT, "pending", "review follow-up filing pending")
    assert len(d.saved("lead")) == len(d.woke) == 1 and not board.creates
    board.reads_left = None
    for _ in range(2):
        cli._spawn_reap(a_for(tmp_path), quiet=True)
        assert state() == (eph.HELD_DRAFT, "filed", None)
        assert len(d.saved()) == len(d.woke) == len(board.creates) == 1
    assert [r["name"] for r in eph.records(tmp_path)] == [rec["name"]] and eph.tickets(tmp_path) == []
    assert queued.row["draft"] is True and queued.row["labels"] == [{"name": "hold"}]


class LateBoard:
    """A board that answers again and holds nothing of this job yet."""

    def __init__(self):
        self.children, self.links = [], []

    def look(self, rec, rows=None):
        return result_delivery.Seen("open", (), ())

    def __call__(self, rec, body):
        self.children.append(rec["name"])
        return "child-1"

    def deliver(self, root):
        return result_delivery.retry(root, self, lambda name: lambda item, body: self.links.append(item))


def test_a_result_that_reaches_its_item_late_keeps_the_notice(tmp_path):
    """The late delivery makes the evidence `posted`. That is what lets a lead's
    stop retire a routine result, and this one is not routine."""
    d, board = Delivery(tmp_path, answer=False), LateBoard()
    d.away = True
    rec = review(tmp_path, forge())
    d.end(rec)
    (event,) = d.saved()
    assert event["to"] == "lead" and "held draft" in event["detail"]
    for _ in range(2):
        assert board.deliver(tmp_path) == ([], [])
    assert eph.read(tmp_path, rec["name"])["report_evidence"]["state"] == "posted"
    assert board.children == [rec["name"]] and board.links == ["it-1"]
    (shown,) = stop(tmp_path, d)
    assert shown.frm == rec["name"] and stop(tmp_path, d) == []
    assert len(d.saved()) == len(d.woke) == 1


@pytest.mark.parametrize("late_first", [True, False])
def test_a_queued_reading_and_a_late_result_make_one_event(tmp_path, queued, late_first):
    """With no item record the administrator hears of the job at its ending. That
    is its one event, whichever of the two later steps comes first."""
    rec, d = queued.start(away=True)
    board = LateBoard()
    steps = [lambda: board.deliver(tmp_path), queued.sweep]
    for step in (steps if late_first else steps[::-1]) * 2:
        step()
    (event,) = d.saved()
    assert event["to"] == "boss" and not event["delivered"] and d.woke == []
    now = eph.read(tmp_path, rec["name"])
    assert now["held_changes"] == eph.HELD_DRAFT and now["report_evidence"]["state"] == "posted"
    assert board.children == [rec["name"]] and len(stop(tmp_path, d, "boss")) == 1
