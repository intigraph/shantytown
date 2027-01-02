"""A finished task job's held draft gets one independent review, and keeps its hold.

The PR lifecycle producer skips drafts and st opens what must wait for a review as
a held draft, so nobody ever asked for that review."""
import json
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, config, ephemeral as eph, ephemeral_archive, pr_events as pe
from shantytown import review_handoff as rh, review_hold
from test_ephemeral import _rec, _st, store  # noqa: F401 - fixture

HEAD, NEW, OLD = "a" * 40, "b" * 40, "c" * 40
EID = pe.event_id("o/n", 7, HEAD, "review")
AUTHOR, OPENER, FIXER, BUSY = (f"eph-task-00000{n}" for n in range(1, 5))
OTHER = "eph-review-000005"


class Forge:
    def __init__(self):
        self.reviews, self.comments, self.calls, self.fail = [], [], [], ()
        self.pull = dict(
            number=7, state="open", merged=False, draft=True, title="fix(module): finish the change",
            author_association="MEMBER", labels=[{"name": "hold"}],
            head=dict(ref="wt/author", sha=HEAD, repo={"full_name": "o/n"}),
            base=dict(ref="main", sha=OLD, repo={"full_name": "o/n"}))

    def __call__(self, path, *_):
        self.calls.append(path)
        if any(part in path for part in self.fail):
            raise RuntimeError("offline")
        if "/reviews" in path:
            return list(self.reviews)
        if "/comments" in path:
            return list(self.comments)
        assert path == "repos/o/n/pulls/7", path
        return json.loads(json.dumps(self.pull))


@pytest.fixture
def town(store, monkeypatch):
    root, _panes, launched = store
    settings(root)
    forge = Forge()
    item = SimpleNamespace(id="it-1", status="open", labels=[], priority=1, title="t")
    said, drains = [], []

    def get(wanted):
        if item.status == "offline":
            raise RuntimeError("offline")
        return SimpleNamespace(**{**vars(item), "id": wanted})

    monkeypatch.setattr(cli, "_gh_json", forge)
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: SimpleNamespace(get=get))
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: drains.append(1))
    monkeypatch.setattr(cli, "_drain_event_raise",
                        lambda a, ev, outcome, text, key: said.append((outcome, text, key)) or True)
    return SimpleNamespace(root=root, forge=forge, item=item, launched=launched, said=said)


def settings(root, on=True, agents=2, extra=""):
    (root / "shantytown.toml").write_text(
        f"[ephemeral]\nmax_agents = {agents}\nunattended = false\nrequire_verified_identity = true\n"
        f"recruit = false\nreview_handoff = {str(on).lower()}\n{extra}")


def publish(root, name=AUTHOR, head=HEAD, *, verdict="done", said="waits-for-merge", cause="report",
            change=lambda rec: None, hold=True, now=None, pr=7, branch="wt/author", torn_down=True, **fields):
    """A task job that ends as st records it: the ending's publication, then the result.

    Not `torn_down`, it stays ENDING: the result is there, its pane may still be up."""
    now = now or time.time()
    bound = dict(repo="o/n", pr=pr, branch=branch, head=head)
    rec = _rec(root, name=name, item="it-1", repo="o/n", now=now, state=eph.LIVE)
    held = {"hold": {"set": True, "draft": True}} if hold else {}
    rec.update(pr=pr, publication=dict(bound, verified=True, **held), publication_binding=dict(bound),
               end_publication=dict(state="published", head=head, pr=pr, final=True, **held),
               item_statement=dict(outcome=said, **({"missing": "tests"} if said == "part" else {})))
    rec.update(fields)
    change(rec)
    eph.write(root, rec)
    eph.record_result(root, name, verdict, "finished", cause, now)
    rec = eph.read(root, name)
    if torn_down:
        rec["state"] = eph.DONE
        eph.write(root, rec)
    return rec


def reviews(root):
    """Every review that exists, as a running job or a queued ticket."""
    return [row for row in [*eph.live(root), *eph.tickets(root)] if row["job"] == "review"]


def drain(town):
    _st(town.root, "--drain")
    return (eph.read(town.root, AUTHOR) or {}).get(rh.FIELD) or {}


# ---------------------------------------------------------------- the handoff

def test_a_finished_held_draft_gets_one_review_at_its_exact_head(town):
    publish(town.root)
    assert drain(town)["state"] == rh.ADMITTED
    (job,) = reviews(town.root)
    assert (job["repo"], job["pr"], job["head"], job["item"]) == ("o/n", 7, HEAD, "it-1")
    # The lifecycle's own key, so either side finds what the other one did.
    assert job["request_id"] == EID and rh.dispatched(job)
    assert [card.name for card in town.launched] == [job["name"]]
    assert pe.settled(town.root)[EID]["outcome"] == "admitted"
    assert town.forge.pull["draft"] is True and town.forge.pull["labels"] == [{"name": "hold"}]


def test_the_ending_starts_the_drain_and_a_settled_handoff_does_not(store):
    root = store[0]
    settings(root)
    publish(root)
    assert rh.waiting(root, time.time())
    rh._settle(root, AUTHOR, eph.read(root, AUTHOR)[rh.FIELD]["since"], state=rh.COVERED)
    assert not rh.waiting(root, time.time())


def test_kick_drain_starts_a_drain_for_a_handoff_alone(store, monkeypatch):
    root, started = store[0], []
    settings(root)
    monkeypatch.setattr(eph.subprocess, "Popen", lambda argv, **k: started.append(argv) or SimpleNamespace(pid=1))
    monkeypatch.setattr(eph, "_recruits", lambda r: False)
    eph.kick_drain(root)
    assert started == []
    publish(root)
    eph.kick_drain(root)
    assert len(started) == 1


def test_a_replay_queues_nothing_more(town):
    publish(town.root)
    drain(town)
    drain(town)
    assert len(reviews(town.root)) == 1 and len(town.launched) == 1


def test_a_crash_after_the_ticket_finds_that_ticket_again(town):
    settings(town.root, agents=1)
    _rec(town.root, name=BUSY, item="it-9", state=eph.LIVE)
    publish(town.root)
    before = eph.read(town.root, AUTHOR)
    drain(town)
    (ticket,) = reviews(town.root)
    # The process died before it wrote what it had done.
    eph.write(town.root, before)
    pe.ledger_path(town.root).unlink()
    assert drain(town)["state"] == rh.ADMITTED
    assert [t["id"] for t in reviews(town.root)] == [ticket["id"]]
    assert pe.settled(town.root)[EID]["outcome"] == "admitted"


def test_a_full_pool_queues_the_review_instead_of_launching_it(town):
    settings(town.root, agents=1)
    _rec(town.root, name=BUSY, item="it-9", state=eph.LIVE)
    publish(town.root)
    assert drain(town)["state"] == rh.ADMITTED
    (ticket,) = eph.tickets(town.root)
    assert ticket["automatic_pr"] is True and ticket["requester"] == "pool" and town.launched == []


@pytest.mark.parametrize("state", ["draining", "off"])
def test_a_pool_that_takes_no_work_keeps_the_handoff_without_a_forge_read(town, monkeypatch, state):
    publish(town.root)
    if state == "off":
        settings(town.root, agents=0)
    else:
        monkeypatch.setattr(eph, "pool_state", lambda *a, **k: dict(size=None, paused=False, draining=True))
    left = drain(town)
    assert left["state"] == rh.PENDING and left["attempts"] == 0
    assert reviews(town.root) == [] and town.forge.calls == []


# ---------------------------------------------------------------- nothing is recorded

def _set(path, value):
    def change(rec):
        *way, last = path.split(".")
        for key in way:
            rec = rec[key]
        rec[last] = value
    change.__name__ = f"{path}={str(value)[:12]}"
    return change


def _name(fields):
    """Stable ids: the repr of a function has its address, and workers then disagree."""
    return " ".join(f"{key}:{getattr(value, '__name__', value)}" for key, value in fields.items())


@pytest.mark.parametrize("fields", [
    dict(verdict="blocked"), dict(verdict="failed"), dict(cause="timeout"),
    dict(read_only=True), dict(no_pr=True),
    dict(change=_set("end_publication.draft", True)),        # an unfinished member of a haul
    dict(change=_set("end_publication.final", False)),
    dict(change=_set("end_publication.final", 1)),
    dict(change=_set("end_publication.state", "push-failed")),
    dict(change=_set("end_publication.head", NEW)),
    dict(change=_set("end_publication.pr", 8)),
    dict(change=_set("publication.verified", "yes")),
    dict(change=_set("publication.head", NEW)),
    dict(change=_set("publication.branch", "wt/other")),
    dict(change=_set("publication_binding.repo", "o/other")),
    dict(change=_set("publication_binding", None)),
    dict(change=_set("publication_binding", "a" * 5000)),
    dict(change=_set("item", "it 1; rm")),
    dict(change=_set("forge", "forgejo")),
    dict(head="a" * 39), dict(head="A" * 40), dict(pr=True), dict(pr=0), dict(branch=""),
], ids=_name)
def test_an_ending_that_does_not_prove_the_publication_asks_for_nothing(town, fields):
    publish(town.root, **fields)
    drain(town)
    assert reviews(town.root) == [] and town.forge.calls == []
    rec = eph.read(town.root, AUTHOR)
    # A done job whose draft stays held says why; the others ended without one.
    told = rec["result"]["verdict"] == "done" and rec["end_publication"]["state"] == "published"
    assert (rec.get(rh.FIELD) or {}).get("state") == (rh.DECLINED if told else None)
    assert not told or rec[rh.FIELD]["reason"]


@pytest.mark.parametrize("said", ["part", "completes", "waits-for-merge", None])
def test_what_the_job_says_about_its_item_does_not_stop_the_review(town, said):
    """`part` says that the item has more to do, nothing about the pull request."""
    change = (lambda rec: rec.pop("item_statement")) if said is None else (lambda rec: None)
    before = publish(town.root, said=said, change=change)
    assert drain(town)["state"] == rh.ADMITTED
    drain(town)
    (job,) = reviews(town.root)
    assert job["head"] == HEAD and town.item.status == "open"
    after = eph.read(town.root, AUTHOR)
    assert (after.get("item_statement"), after.get("item_status")) == (
        before.get("item_statement"), before.get("item_status"))


def _no_pull_request(rec):
    rec.update(pr=None, publication=None, publication_binding=None,
               end_publication=dict(state="pushed", head=HEAD, branch="wt/author"))


@pytest.mark.parametrize("said", ["part", "completes"])
def test_a_job_without_a_pull_request_asks_for_nothing_and_says_nothing(town, said):
    publish(town.root, said=said, change=_no_pull_request)
    drain(town)
    assert reviews(town.root) == [] and rh.FIELD not in eph.read(town.root, AUTHOR)


def test_a_job_that_delivered_with_open_points_gets_no_review_and_the_record_says_so(town):
    publish(town.root, AUTHOR, said="part", state=eph.LIVE)
    rec = eph.read(town.root, AUTHOR)
    rec.pop(rh.FIELD)
    rec.update(result=None, state=eph.LIVE)
    eph.write(town.root, rec)
    eph.record_result(town.root, AUTHOR, "done", "finished", "report", time.time(), residuals=True)
    assert drain(town)["state"] == rh.DECLINED and reviews(town.root) == []
    assert "open points" in eph.read(town.root, AUTHOR)[rh.FIELD]["reason"]


@pytest.mark.parametrize("held,told", [({}, False), ({"draft_kept": True}, True),
                                       ({"hold": {"set": False}}, False), ({"hold": {"set": True}}, True)],
                         ids=str)
def test_only_a_draft_that_stays_held_is_worth_a_word(town, held, told):
    def change(rec):
        rec["forge"] = "forgejo"
        rec["end_publication"].pop("hold")
        rec["end_publication"].update(held)
    publish(town.root, change=change)
    got = eph.read(town.root, AUTHOR).get(rh.FIELD)
    assert (got or {}).get("reason") == ("drafts on this forge are not covered" if told else None)


def test_the_list_shows_a_declined_handoff_once_and_for_a_day(town):
    rec = publish(town.root, change=_set("end_publication.final", False))
    def shown(after):
        return [row for row in eph.render([rec], time.time() + after) if "no automatic review" in row]
    (row,) = shown(0)
    assert AUTHOR in row and "not a finished one" in row
    assert shown(rh.TTL_S + 60) == []
    # A record from before the time was kept with it.
    rec[rh.FIELD].pop("at")
    assert shown(0) == []


def test_switched_off_records_nothing_and_a_later_switch_on_backfills_nothing(town):
    settings(town.root, on=False)
    publish(town.root)
    assert rh.FIELD not in eph.read(town.root, AUTHOR)
    settings(town.root)
    drain(town)
    assert reviews(town.root) == [] and town.forge.calls == []


def test_a_handoff_that_cannot_be_recorded_never_loses_the_result(town, monkeypatch):
    def broken(rec):
        raise OSError("disk")
    monkeypatch.setattr(rh, "_proof", broken)
    rec = publish(town.root)
    assert rec["result"]["verdict"] == "done" and rec[rh.FIELD]["state"] == rh.DECLINED
    assert any("not recorded (OSError)" in row for row in eph.render([rec], time.time()))


# ---------------------------------------------------------------- the live state can only stop it

@pytest.mark.parametrize("change,state", [
    (dict(head=dict(ref="wt/author", sha=NEW, repo={"full_name": "o/n"})), rh.SUPERSEDED),
    (dict(state="closed"), rh.SUPERSEDED),
    (dict(state="closed", merged=True), rh.SUPERSEDED),
    (dict(draft=False), rh.DECLINED),
    (dict(labels=[]), rh.DECLINED),
    (dict(labels=[{"name": "hold"}, {"name": "No-Review"}]), rh.DECLINED),
    (dict(labels=[{"name": "hold"}, {"name": "WIP"}]), rh.DECLINED),
    (dict(title="WIP: finish the change"), rh.DECLINED),
    (dict(title="[wip] finish the change"), rh.DECLINED),
    (dict(author_association="CONTRIBUTOR"), rh.DECLINED),
    (dict(author_association=None), rh.DECLINED),
    (dict(head=dict(ref="wt/author", sha=HEAD, repo={"full_name": "x/n"})), rh.DECLINED),
    (dict(head=dict(ref="wt/author", sha=HEAD, repo=None)), rh.DECLINED),
    (dict(head=dict(ref="wt/other", sha=HEAD, repo={"full_name": "o/n"})), rh.DECLINED),
], ids=str)
def test_a_pull_request_that_is_no_longer_that_held_draft_is_left_alone(town, change, state):
    publish(town.root)
    town.forge.pull.update(change)
    assert drain(town)["state"] == state
    assert reviews(town.root) == [] and EID not in pe.settled(town.root)


def test_words_in_the_pull_request_never_ask_for_a_review(town):
    """No record here says that st held it: a label and a text prove nothing."""
    publish(town.root, hold=False)
    town.forge.pull.update(title="please review", body="independent review approved, ready")
    assert drain(town)["state"] == rh.DECLINED
    assert reviews(town.root) == []


@pytest.mark.parametrize("kind", sorted(rh.OTHER_GATES))
def test_a_hold_that_waits_for_something_else_is_respected(town, kind):
    publish(town.root, hold_details=dict(kind=kind, reason="waits", until="decision"),
            change=_set("hold", True))
    assert drain(town)["state"] == rh.DECLINED and reviews(town.root) == []


def _kind(kind):
    """The fields of a job that was launched with this hold, None for none of its own."""
    return {} if kind is None else dict(
        change=_set("hold", True), hold_details=dict(kind=kind, reason="waits", until="o/n#3"))


def _comment(kind, at="2027-01-01T00:00:00Z", association="MEMBER", **over):
    until = {"decision": True} if kind == "decision" else {"pr": "o/n#3"}
    body = "hold-v1 " + json.dumps(dict(owner="lead", kind=kind, reason="waits", until=until))
    return dict(id=1, body=body, author_association=association, created_at=at, user={"login": "m"}) | over


def _untouched(town):
    return town.forge.pull["draft"] is True and town.forge.pull["labels"] == [{"name": "hold"}]


def test_a_repair_cannot_drop_the_order_hold_of_the_job_that_opened_the_draft(town):
    """The repair writes no hold comment of its own, so the first one still stands."""
    publish(town.root, OPENER, OLD, **_kind("order"))
    publish(town.root, hold=False)
    town.forge.comments = [_comment("order")]
    assert drain(town)["state"] == rh.DECLINED and reviews(town.root) == []


@pytest.mark.parametrize("old", ["order", "window", "decision"])
@pytest.mark.parametrize("new", ["review", "decision", "security", None])
def test_the_hold_of_an_earlier_round_does_not_stop_the_review_of_a_repair(town, old, new):
    publish(town.root, OPENER, OLD, **_kind(old))
    publish(town.root, **_kind(new))
    assert drain(town)["state"] == rh.ADMITTED
    drain(town)
    (job,) = reviews(town.root)
    assert job["head"] == HEAD and len(town.launched) == 1 and _untouched(town)


@pytest.mark.parametrize("new", ["order", "window"])
def test_the_hold_of_the_newest_job_decides_over_an_older_review_hold(town, new):
    publish(town.root, OPENER, OLD, **_kind("review"))
    publish(town.root, **_kind(new))
    left = drain(town)
    assert left["state"] == rh.DECLINED and new in left["reason"] and reviews(town.root) == []


@pytest.mark.parametrize("first,second,state", [
    ("order", "review", rh.DECLINED), ("review", "order", rh.DECLINED), ("window", None, rh.DECLINED),
    ("order", "window", rh.DECLINED), ("order", "order", rh.DECLINED),
    # Whichever is the newest, the answer is the same.
    ("review", "review", rh.ADMITTED), ("decision", "review", rh.ADMITTED)])
def test_two_jobs_for_one_head_decide_only_when_they_agree(town, first, second, state):
    publish(town.root, OPENER, **_kind(first))
    eph.write(town.root, {k: v for k, v in eph.read(town.root, OPENER).items() if k != rh.FIELD})
    publish(town.root, **_kind(second))
    left = drain(town)
    assert left["state"] == state and len(reviews(town.root)) == (state == rh.ADMITTED)
    if first != second and state == rh.DECLINED:
        assert "different holds" in left["reason"]


def test_a_job_without_an_end_time_leaves_the_newest_unknown(town):
    publish(town.root, OPENER)
    rec = eph.read(town.root, OPENER)
    eph.write(town.root, {k: v for k, v in rec.items() if k not in (rh.FIELD, "ended_at")})
    publish(town.root)
    left = drain(town)
    assert left["state"] == rh.DECLINED and "no end time" in left["reason"]


@pytest.mark.parametrize("comment", [None, "review"])
@pytest.mark.parametrize("kind", sorted(rh.OTHER_GATES))
def test_the_hold_of_the_publishing_job_counts_before_its_teardown(town, kind, comment):
    """Any other ending starts a drain, so one can run while this job is still ENDING.
    Its own record was left out then, and a review was queued against its hold."""
    publish(town.root, torn_down=False, **_kind(kind))
    assert eph.read(town.root, AUTHOR)["state"] == eph.ENDING
    town.forge.comments = [_comment(comment)] if comment else []
    left = drain(town)
    assert left["state"] == rh.DECLINED and f"({kind})" in left["reason"]
    eph.write(town.root, dict(eph.read(town.root, AUTHOR), state=eph.DONE))
    drain(town)
    assert reviews(town.root) == [] and town.launched == [] and _untouched(town)


@pytest.mark.parametrize("old", [None, "order", "decision"])
@pytest.mark.parametrize("new", ["review", "decision", None])
def test_a_review_asked_for_before_the_teardown_is_queued_once(town, old, new):
    publish(town.root, OPENER, OLD, **_kind(old))
    publish(town.root, torn_down=False, **_kind(new))
    assert drain(town)["state"] == rh.ADMITTED
    eph.write(town.root, dict(eph.read(town.root, AUTHOR), state=eph.DONE))
    drain(town)
    (job,) = reviews(town.root)
    assert job["head"] == HEAD and len(town.launched) == 1 and _untouched(town)


@pytest.mark.parametrize("first,second", [("order", "review"), ("review", "order"), ("window", None)])
def test_an_ending_job_makes_the_newest_one_as_unclear_as_a_finished_one(town, first, second):
    publish(town.root, OPENER, **_kind(first))
    eph.write(town.root, {k: v for k, v in eph.read(town.root, OPENER).items() if k != rh.FIELD})
    publish(town.root, torn_down=False, **_kind(second))
    left = drain(town)
    assert left["state"] == rh.DECLINED and "different holds" in left["reason"]
    assert reviews(town.root) == []


def test_an_ending_job_without_an_end_time_leaves_the_newest_unknown(town):
    rec = publish(town.root, torn_down=False)
    eph.write(town.root, {k: v for k, v in rec.items() if k != "ended_at"})
    left = drain(town)
    assert left["state"] == rh.DECLINED and "no end time" in left["reason"]


def test_a_job_that_has_no_result_yet_is_waited_for_and_does_not_decide(town):
    """Its publication is not its last word: the head can still move."""
    publish(town.root)
    rec = publish(town.root, FIXER, torn_down=False, **_kind("order"))
    rec.pop(rh.FIELD)
    for state in (eph.LIVE, eph.ENDING):
        eph.write(town.root, dict(rec, state=state, result=None))
        assert rh._gate(town.root, rh.binding(eph.read(town.root, AUTHOR))) == ""
        left = drain(town)
        assert left["state"] == rh.PENDING and left["attempts"] == 0 and reviews(town.root) == []


@pytest.mark.parametrize("text", ["{", "[]"])
@pytest.mark.parametrize("name,state", [(OPENER, rh.DECLINED), (OTHER, rh.ADMITTED)])
def test_an_unreadable_task_record_leaves_the_newest_unknown(town, text, name, state):
    """A damaged record of a review cannot be the job that published the head."""
    publish(town.root)
    (eph.ledger_dir(town.root) / f"{name}.json").write_text(text)
    left = drain(town)
    assert left["state"] == state
    assert state == rh.ADMITTED or "could not be read" in left["reason"]


@pytest.mark.parametrize("kind", [None, "later", ["order"]], ids=str)
def test_a_hold_whose_kind_cannot_be_read_never_gets_a_review(town, kind):
    publish(town.root, change=_set("hold", True), hold_details=dict(kind=kind))
    drain(town)
    assert reviews(town.root) == []


def _archive(root, name):
    rec = dict(eph.read(root, name), ended_at=time.time() - 90 * 86400)
    path = eph.ledger_dir(root) / f"{name}.json"
    month = time.strftime("%Y-%m", time.gmtime(rec["ended_at"]))
    target = ephemeral_archive.archive_dir(root) / month
    target.mkdir(parents=True, exist_ok=True)
    with ephemeral_archive.index_path(root).open("a") as index:
        index.write(json.dumps({**{k: rec.get(k) for k in ephemeral_archive.INDEX_KEYS}, "month": month}) + "\n")
    (target / path.name).write_text(json.dumps(rec))
    path.unlink()
    return target / path.name


@pytest.mark.parametrize("head,state", [(OLD, rh.ADMITTED), (HEAD, rh.DECLINED)])
def test_an_archived_job_counts_only_for_the_head_it_published(town, head, state):
    publish(town.root, OPENER, head, **_kind("order"))
    _archive(town.root, OPENER)
    publish(town.root)
    assert drain(town)["state"] == state


def test_an_archived_record_proves_that_st_held_it_and_a_damaged_one_declines(town):
    publish(town.root, OPENER, OLD)
    path = _archive(town.root, OPENER)
    publish(town.root, hold=False)
    before = eph.read(town.root, AUTHOR)
    good = path.read_text()
    path.write_text(good[:40])
    assert "could not be read" in drain(town)["reason"]
    path.write_text(good)
    eph.write(town.root, before)
    assert drain(town)["state"] == rh.ADMITTED


def test_the_hold_of_another_pull_request_does_not_count(town):
    publish(town.root, OPENER, pr=8, branch="wt/b", **_kind("order"))
    publish(town.root)
    assert drain(town)["state"] == rh.ADMITTED


@pytest.mark.parametrize("comments,state", [
    ([_comment("order")], rh.DECLINED), ([_comment("window")], rh.DECLINED),
    ([_comment("decision")], rh.ADMITTED), ([_comment("security")], rh.ADMITTED),
    ([_comment("order"), _comment("review", "2027-01-01T00:01:00Z", id=2)], rh.ADMITTED),
    ([_comment("review"), _comment("order", "2027-01-01T00:01:00Z", id=2)], rh.DECLINED),
    ([_comment("order", association="NONE")], rh.ADMITTED),
    ([_comment("order", body='say hold-v1 {"kind":"order"}')], rh.ADMITTED),
    ([_comment("order", body="hold-v1")], rh.PENDING),
    ([_comment("order", body='hold-v1 {"kind":"ord')], rh.PENDING),
    ([_comment("order", body='hold-v1 ["order"]')], rh.PENDING),
    ([_comment("later")], rh.PENDING),
    ([_comment("order", "yesterday")], rh.PENDING),
], ids=lambda value: value if isinstance(value, str) else "+".join(row["body"][:60] for row in value))
def test_the_newest_hold_comment_of_an_insider_counts(town, comments, state):
    publish(town.root)
    town.forge.comments = comments
    left = drain(town)
    assert left["state"] == state and len(reviews(town.root)) == (state == rh.ADMITTED)
    assert state != rh.PENDING or "UNKNOWN" in left["reason"]
    assert _untouched(town)


def test_a_repair_of_a_held_draft_is_reviewed_at_its_new_head(town):
    """The repair itself set no hold; the record of the job that opened it has it."""
    publish(town.root, OPENER, OLD)
    publish(town.root, hold=False)
    drain(town)
    (job,) = reviews(town.root)
    assert job["head"] == HEAD
    assert eph.read(town.root, OPENER)[rh.FIELD]["state"] == rh.SUPERSEDED


@pytest.mark.parametrize("change", [dict(status="closed"), dict(labels=["no-review"]), dict(labels=["WIP"]),
                                    dict(labels=["Hold"]), dict(labels=["do-not-merge"])],
                         ids=str)
def test_the_work_item_can_decline_a_review(town, change):
    publish(town.root)
    vars(town.item).update(change)
    assert drain(town)["state"] == rh.DECLINED and reviews(town.root) == []


# ---------------------------------------------------------------- somebody already has it

@pytest.mark.parametrize("request_id", [None, EID])
def test_a_review_that_a_person_or_the_lifecycle_started_is_enough(town, request_id):
    publish(town.root)
    _rec(town.root, name=OTHER, job="review", item="it-5", repo="o/n", pr=7, head=HEAD,
         request_id=request_id, state=eph.LIVE)
    assert drain(town)["state"] == rh.COVERED
    assert [r["name"] for r in reviews(town.root)] == [OTHER] and town.forge.calls == []


def test_a_review_queued_while_the_forge_was_read_wins_the_race(town, monkeypatch):
    publish(town.root)
    real = rh._reviewed

    def meanwhile(gh, b):
        _rec(town.root, name=OTHER, job="review", item="it-5", repo="o/n", pr=7, head=HEAD, state=eph.LIVE)
        return real(gh, b)
    monkeypatch.setattr(rh, "_reviewed", meanwhile)
    assert drain(town)["state"] == rh.COVERED
    assert [r["name"] for r in reviews(town.root)] == [OTHER]


def test_the_lifecycle_finds_the_handed_off_review_by_its_own_key(town):
    """A draft marked ready later offers the same head again; it is settled."""
    publish(town.root)
    drain(town)
    assert pe.settled(town.root)[EID]["outcome"] == "admitted"
    assert _st(town.root, "--ephemeral", "--job", "review", "--item", "it-5", "--harness", "claude",
               "--repo", "o/n", "--pr", "7", "--head", HEAD) == cli.REFUSED


def test_a_cancelled_ticket_is_not_queued_again(town):
    settings(town.root, agents=1)
    _rec(town.root, name=BUSY, item="it-9", state=eph.LIVE)
    publish(town.root)
    before = eph.read(town.root, AUTHOR)
    drain(town)
    (ticket,) = eph.tickets(town.root)
    eph.drop(town.root, ticket["id"], "cancelled", time.time())
    eph.write(town.root, before)
    assert drain(town)["state"] == rh.COVERED and reviews(town.root) == []


@pytest.mark.parametrize("where", ["job", "review", "comment"])
def test_a_verdict_at_this_head_is_enough(town, where):
    publish(town.root)
    if where == "job":
        _rec(town.root, name=OTHER, job="review", item="it-5", repo="o/n", pr=7, state=eph.DONE,
             reviewed_head=HEAD, result={"verdict": "approve", "summary": "ok"})
    elif where == "review":
        town.forge.reviews = [dict(state="APPROVED", commit_id=HEAD, submitted_at="2027-01-01T00:00:00Z",
                                   author_association="MEMBER", user={"login": "m"})]
    else:
        town.forge.comments = [dict(body=f"APPROVE at head {HEAD}", author_association="OWNER",
                                    created_at="2027-01-01T00:00:00Z")]
        assert eph.review_verdicts([], town.forge.comments), "the fixture is no verdict comment"
    assert drain(town)["state"] == rh.COVERED and reviews(town.root) == []


@pytest.mark.parametrize("row", [dict(commit_id=OLD, author_association="MEMBER"),
                                 dict(commit_id=HEAD, author_association="NONE")], ids=str)
def test_an_older_verdict_or_one_by_an_outsider_is_none(town, row):
    publish(town.root)
    town.forge.reviews = [dict(state="APPROVED", submitted_at="2027-01-01T00:00:00Z",
                               user={"login": "m"}, **row)]
    assert drain(town)["state"] == rh.ADMITTED


@pytest.mark.parametrize("other", [dict(item="it-1"), dict(item="it-5", pr=7)], ids=str)
def test_work_that_will_move_the_head_comes_first(town, other):
    publish(town.root)
    _rec(town.root, name=FIXER, job="task", repo="o/n", state=eph.LIVE, **other)
    left = drain(town)
    assert left["state"] == rh.PENDING and left["attempts"] == 0
    assert reviews(town.root) == [] and town.forge.calls == []
    assert not rh.waiting(town.root, time.time())     # no drain of its own, its end starts one
    rec = eph.read(town.root, FIXER)
    eph.write(town.root, dict(rec, state=eph.DONE))
    assert drain(town)["state"] == rh.ADMITTED


def test_the_round_cap_stops_it_and_tells_the_administrator_once(town):
    publish(town.root)
    for n in range(pe.MAX_REVIEW_ROUNDS):
        head = str(n + 1) * 40
        _rec(town.root, name=f"eph-review-00001{n}", job="review", item="it-1", repo="o/n", pr=7, head=head,
             state=eph.DONE, reviewed_head=head, ended_at=time.time() - 100 + n,
             result={"verdict": "request-changes", "summary": "no", "cause": "report", "at": time.time()})
    assert drain(town)["state"] == rh.CAPPED
    drain(town)
    assert reviews(town.root) == [] and [row[0] for row in town.said] == ["review-handoff-capped"]


# ---------------------------------------------------------------- unknown is not a yes

@pytest.mark.parametrize("what", ["pulls/7", "/reviews", "/comments", "item", "item labels", "draft", "labels",
                                  "title", "sha"])
def test_an_unreadable_fact_waits_and_is_asked_again(town, what):
    publish(town.root)
    good = json.loads(json.dumps(town.forge.pull))
    if what == "item":
        town.item.status = "offline"
    elif what == "item labels":
        town.item.labels = None
    elif what in ("draft", "title"):
        town.forge.pull[what] = None
    elif what == "labels":
        town.forge.pull["labels"] = [{"id": 1}]
    elif what == "sha":
        town.forge.pull["head"]["sha"] = HEAD[:12]
    else:
        town.forge.fail = (what,)
    left = drain(town)
    assert left["state"] == rh.PENDING and left["attempts"] == 1 and "UNKNOWN" in left["reason"]
    assert left["not_before"] > time.time() + 200 and reviews(town.root) == []
    asked = len(town.forge.calls)
    drain(town)
    assert len(town.forge.calls) == asked, "asked again before its delay was over"
    # The same handoff goes through once the fact can be read.
    town.forge.fail, town.forge.pull, town.item.status, town.item.labels = (), good, "open", []
    rec = eph.read(town.root, AUTHOR)
    rec[rh.FIELD]["not_before"] = 0
    eph.write(town.root, rec)
    assert drain(town)["state"] == rh.ADMITTED and len(reviews(town.root)) == 1


@pytest.mark.parametrize("spent", [dict(attempts=rh.MAX_ATTEMPTS), dict(since=1.0)], ids=str)
def test_the_attempts_end_and_the_administrator_hears_it_once(town, spent):
    publish(town.root)
    rec = eph.read(town.root, AUTHOR)
    rec[rh.FIELD].update(spent)
    eph.write(town.root, rec)
    assert drain(town)["state"] == rh.EXPIRED
    drain(town)
    assert reviews(town.root) == [] and town.forge.calls == ["repos/o/n/pulls/7"]
    ((outcome, text, key),) = town.said
    assert outcome == "review-handoff-expired" and "o/n#7" in text and EID in key


@pytest.mark.parametrize("change,state", [
    (dict(head=dict(ref="wt/author", sha=NEW, repo={"full_name": "o/n"})), rh.SUPERSEDED),
    (dict(state="closed"), rh.SUPERSEDED),
    # Not proved to be over: somebody has to hear that no review came.
    (dict(head=dict(ref="wt/author", sha=NEW[:12], repo={"full_name": "o/n"})), rh.EXPIRED),
    (dict(state=None), rh.EXPIRED),
    (None, rh.EXPIRED),
], ids=str)
def test_an_end_is_quiet_only_when_the_head_is_proved_superseded(town, change, state):
    publish(town.root)
    rec = eph.read(town.root, AUTHOR)
    rec[rh.FIELD]["since"] = 1.0
    eph.write(town.root, rec)
    if change is None:
        town.forge.fail = ("pulls/7",)
    else:
        town.forge.pull.update(change)
    assert drain(town)["state"] == state
    assert len(town.said) == (state == rh.EXPIRED) and reviews(town.root) == []


def test_an_end_that_nobody_could_be_told_about_stays_open(town, monkeypatch):
    publish(town.root)
    rec = eph.read(town.root, AUTHOR)
    rec[rh.FIELD]["attempts"] = rh.MAX_ATTEMPTS
    eph.write(town.root, rec)
    monkeypatch.setattr(cli, "_drain_event_raise", lambda *a: False)
    assert drain(town)["state"] == rh.PENDING


def _fill(town):
    settings(town.root, agents=1)
    _rec(town.root, name=BUSY, item="it-9", state=eph.LIVE)


def _free(town):
    eph.write(town.root, dict(eph.read(town.root, BUSY), state=eph.DONE))


def _queued(town):
    """The handoff's ticket waits for a slot, and then the slot is free."""
    _fill(town)
    publish(town.root)
    drain(town)
    (ticket,) = eph.tickets(town.root)
    assert rh.dispatched(ticket) and town.launched == []
    _free(town)
    return ticket


#: What a person can set, on either side, to say that nobody should review it now.
MARKS = [("pull", dict(labels=[{"name": "hold"}, {"name": "No-Review"}])),
         ("pull", dict(labels=[{"name": "hold"}, {"name": "wip"}])),
         ("pull", dict(title="WIP: finish the change")), ("pull", dict(title=" [wip] finish the change")),
         ("item", dict(labels=["no-review"])), ("item", dict(labels=["WIP"])), ("item", dict(status="closed"))]


@pytest.mark.parametrize("where,mark", MARKS, ids=str)
def test_a_mark_set_while_the_ticket_waits_stops_the_launch(town, where, mark):
    _queued(town)
    (town.forge.pull if where == "pull" else vars(town.item)).update(mark)
    before = json.dumps(town.forge.pull)
    drain(town)
    assert town.launched == [] and reviews(town.root) == []
    drain(town)          # and the dropped ticket does not come back
    assert town.launched == [] and reviews(town.root) == []
    assert json.dumps(town.forge.pull) == before


@pytest.mark.parametrize("where,facts", [
    ("pull", dict(title=None)), ("pull", dict(title=7)), ("pull", dict(labels=None)),
    ("pull", dict(labels=[{"id": 1}])), ("pull", dict(draft=None)), ("pull", dict(number=8)),
    ("pull", dict(state=None)), ("item", dict(labels=None)), ("item", dict(labels="no-review")),
    ("item", dict(labels=[None])), ("item", dict(status=None)), ("item", dict(status="offline")),
], ids=str)
def test_a_mark_that_cannot_be_read_at_launch_keeps_the_ticket(town, where, facts):
    ticket = _queued(town)
    source = town.forge.pull if where == "pull" else vars(town.item)
    good = dict(source)
    source.update(facts)
    drain(town)
    (kept,) = eph.tickets(town.root)
    assert kept["id"] == ticket["id"] and "UNKNOWN" in kept["held"] and town.launched == []
    # The same ticket launches once the fact can be read again.
    source.update(good)
    eph._put(town.root, {k: v for k, v in kept.items() if k != "not_before"})
    drain(town)
    assert len(town.launched) == 1 and eph.tickets(town.root) == []


@pytest.mark.parametrize("labels,launches", [([{"name": "hold"}], 0), ([], 1)], ids=["held", "lifted"])
def test_an_order_hold_written_while_the_ticket_waits_stops_the_launch(town, labels, launches):
    """A comment about a hold that somebody lifted since stops nothing."""
    _queued(town)
    town.forge.comments = [_comment("order")]
    town.forge.pull["labels"] = labels
    drain(town)
    assert len(town.launched) == len(reviews(town.root)) == launches


def test_an_unmarked_ticket_launches_from_the_queue(town):
    _queued(town)
    town.forge.pull.update(title="fix(queue): count WIP items", labels=[{"name": "hold"}, {"name": "wip-limit"}])
    town.item.labels = ["repo:o/n"]
    drain(town)
    (job,) = reviews(town.root)
    assert [card.name for card in town.launched] == [job["name"]] and rh.dispatched(job)


def test_a_review_that_a_person_queued_ignores_the_marks(town):
    """The marks stop st from asking by itself. A person who asks has decided."""
    _fill(town)
    assert _st(town.root, "--ephemeral", "--job", "review", "--item", "it-1", "--harness", "claude",
               "--repo", "o/n", "--pr", "7", "--head", HEAD) == cli.OK
    assert len(eph.tickets(town.root)) == 1
    _free(town)
    town.forge.pull["title"] = "WIP: finish the change"
    town.item.labels = ["no-review"]
    drain(town)
    assert len(town.launched) == 1


@pytest.mark.parametrize("moved", ["head", "closed", "unreadable"])
def test_a_ticket_whose_head_moved_in_the_queue_does_not_launch(town, moved):
    _queued(town)
    if moved == "head":
        town.forge.pull["head"]["sha"] = NEW
    elif moved == "closed":
        town.forge.pull["state"] = "closed"
    else:
        town.forge.fail = ("pulls/7",)
    drain(town)
    assert town.launched == []
    # Unknown keeps the ticket, a definite no ends it.
    assert len(eph.tickets(town.root)) == (1 if moved == "unreadable" else 0)


def test_the_list_shows_what_waits_and_the_record_stays_hot(town):
    town.forge.fail = ("pulls/7",)
    publish(town.root)
    drain(town)
    rec = eph.read(town.root, AUTHOR)
    assert any("review of its held draft" in row and "UNKNOWN" in row
               for row in eph.render([rec], time.time()))
    later = time.time() + 400 * 86400
    rec.pop("item_status", None)
    assert ephemeral_archive.keep_reason(town.root, rec, later) == "review handoff pending"
    rec[rh.FIELD]["state"] = rh.ADMITTED
    assert ephemeral_archive.keep_reason(town.root, rec, later) != "review handoff pending"
    assert not any("review of its held draft" in row for row in eph.render([rec], time.time()))


# ---------------------------------------------------------------- its approve lifts nothing

def _review_record(**over):
    return dict(job="review", repo="o/n", pr=7, forge="github", head=HEAD, recruit=dict(rh.RECRUIT)) | over


def _land(monkeypatch, rec, forge):
    armed = []
    monkeypatch.setattr(cli, "_gh_json", forge)
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k: armed.append(k["approval"]) or ("auto-merge", "armed"))
    return cli._spawn_land_approval(SimpleNamespace(root=None), rec, HEAD), armed


@pytest.mark.parametrize("pull", [dict(), dict(draft=False), dict(labels=[])], ids=str)
def test_an_approve_of_a_handed_off_review_leaves_draft_and_hold(monkeypatch, pull):
    forge = Forge()
    forge.pull.update(pull)
    (state, receipt), armed = _land(monkeypatch, _review_record(), forge)
    assert state == "held" and armed == [] and "a person lifts them" in receipt
    # A lead has to hear of it, or the approved draft waits in silence again.
    assert eph.lifecycle_route(dict(_review_record(), landing={"state": state},
                                    result={"verdict": "approve"})) == eph.TO_LEAD


def test_once_a_person_lifted_both_the_ordinary_landing_applies(monkeypatch):
    forge = Forge()
    forge.pull.update(draft=False, labels=[])
    (state, _), armed = _land(monkeypatch, _review_record(), forge)
    assert state == "auto-merge" and armed == [None]      # and still no right to release a hold


@pytest.mark.parametrize("recruit", [None, {"requester": "chaski", "source": "chaski:pr-opened"}])
def test_an_asked_for_review_lands_and_releases_as_before(monkeypatch, recruit):
    rec = _review_record(recruit=recruit)
    (state, _), armed = _land(monkeypatch, rec, Forge())
    assert state == "auto-merge" and armed == [rec]


def test_an_unreadable_draft_state_lands_nothing(monkeypatch):
    forge = Forge()
    forge.pull["draft"] = None
    with pytest.raises(eph.Refused, match="nothing was landed"):
        _land(monkeypatch, _review_record(), forge)


def test_only_an_asked_for_approve_removes_sts_own_hold(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(review_hold, "release", lambda root, rec, head, **k: asked.append(rec) or ("gone", ""))
    assert cli._spawn_release_own_hold(tmp_path, _review_record(), HEAD) == ([], "")
    assert asked == []
    assert cli._spawn_release_own_hold(tmp_path, _review_record(recruit=None), HEAD) == (["gone"], "")


@pytest.mark.parametrize("bad", [dict(request_id=None), dict(request_id="d" * 64), dict(head=None),
                                 dict(head=NEW), dict(job="task"),
                                 dict(recruit={"requester": "shantytown", "source": "st:other"})], ids=str)
def test_only_this_exact_step_may_carry_the_handoffs_name(bad):
    good = dict(job="review", item="it-1", repo="o/n", pr=7, head=HEAD, request_id=EID,
                recruit=dict(rh.RECRUIT))
    eph.validate(eph.Request(**good))
    with pytest.raises(eph.Refused, match="attribution"):
        eph.validate(eph.Request(**good | bad))


# ---------------------------------------------------------------- config

def test_the_switch_is_a_boolean_and_off_by_default(tmp_path):
    path = tmp_path / "shantytown.toml"
    assert config._ephemeral(path, {}).review_handoff is False
    assert config._ephemeral(path, {"review_handoff": True}).review_handoff is True
    for bad in ("yes", 1, None):
        with pytest.raises(config.ConfigError, match="review_handoff"):
            config._ephemeral(path, {"review_handoff": bad})
