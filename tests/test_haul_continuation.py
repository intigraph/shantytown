"""The one named member of a yielded haul resumes once, and only on complete proof.

Everything here is synthetic and offline: a ledger in tmp_path, a fake board and the
fake launcher of test_ephemeral. The launch path itself is the real queue drain."""
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import bound_haul, cli, config, ephemeral as eph, haul_continuation as hc
from shantytown.protocols import WorkItem
from test_ephemeral import (_rec, _st, _yielded_haul, bound_store, haul_pool,  # noqa: F401 - fixtures
                            running_haul, store)

HEAD = "a" * 40
HAUL, HIGHER, OTHER = "eph-task-000001", "eph-task-000002", "eph-task-000003"
TICKET = "q-" + "f" * 12
NOTE = bound_haul.CHECKPOINT_PREFIX + f"wt/{HAUL} at {HEAD} has finished it-a. Not started."
GRANT = dict(authorized=True, haul="it-h", job=HAUL, member="it-b")


class Board:
    """The tracker: one handed-off haul and its members."""

    def __init__(self):
        self.calls, self.fail = [], ()
        self.data = dict(id="it-h", job=HAUL, state="handed-off", reason="yield", repository="o/n",
                         members=[dict(id=key, position=n) for n, key in enumerate(("it-a", "it-b", "it-c"), 1)])
        self.items = {key: WorkItem(key, title="Title " + key, priority=3, revision=4, issue_type="bug",
                                    description="Description " + key) for key in ("it-b", "it-c")}
        self.comments = {"it-b": [(HAUL, NOTE)]}
        self.after_read = lambda: None

    def haul(self, verb, key):
        self.calls.append((verb, key))
        if "haul" in self.fail:
            raise RuntimeError("offline")
        return json.loads(json.dumps(self.data))

    def show_with_comments(self, key):
        if "item" in self.fail:
            raise RuntimeError("offline")
        rows = [dict(id=n, author=author, text=text)
                for n, (author, text) in enumerate(self.comments.get(key, ()), 1)]
        found = self.items[key], dict(id=key, comments=rows, comments_total=len(rows),
                                      **({"comments_folded": 1} if "comments" in self.fail else {}))
        self.after_read()
        return found

    def get(self, key):
        return self.items[key]

    def update(self, key, **fields):
        self.calls.append(("update", key, fields))


def settings(root, grant=GRANT, extra=""):
    text = ("[ephemeral]\nmax_agents = 2\nunattended = false\nrequire_verified_identity = true\n"
            "recruit = false\n" + extra)
    if grant is not None:
        text += "[ephemeral.haul_continuation]\n" + "".join(
            f"{key} = {json.dumps(value)}\n" for key, value in grant.items())
    (root / "shantytown.toml").write_text(text)


def yielded(root, now, **fields):
    """The ledger record that a held, published and torn-down yield leaves."""
    bound = dict(repo="o/n", pr=7, branch="wt/" + HAUL, head=HEAD)
    rec = _rec(root, name=HAUL, item="it-h", repo="o/n", harness="claude", now=now - 900, state=eph.DONE)
    rec.update(
        bound_members=["it-a", "it-b", "it-c"], hold=True, hold_details=None, task_brief="Offline tests only.",
        result=dict(verdict="yielded", cause="report", summary="stop (yield)", at=now - 590),
        ended_at=now - 590, torn_down_at=now - 580,
        publication=dict(bound, verified=True), publication_binding=dict(bound),
        end_publication=dict(state="published", head=HEAD, pr=7, final=True, hold={"set": True, "draft": True}),
        bound_haul=dict(
            started=True, ending=True, finished=True, handoff="yield", reason="yield",
            yielded_to=dict(item="it-p0", ticket=TICKET, at=now - 600),
            members=[dict(id="it-a", position=1, base=HEAD, outcome="done", commit=HEAD, reported=True),
                     dict(id="it-b", position=2, checkpoint_comment=NOTE),
                     dict(id="it-c", position=3, checkpoint_comment=NOTE)],
            actuals=dict(members=[dict(id="it-a", outcome="done"), dict(id="it-b", outcome="not-started"),
                                  dict(id="it-c", outcome="not-started")])))
    rec.update(fields)
    eph.write(root, rec)
    return rec


def higher(root, now, **fields):
    """The more urgent job: it got the slot after the yield and its prompt."""
    return _rec(root, name=HIGHER, item="it-p0", repo="o/n", now=now - 500, ticket=TICKET,
                **{**dict(state=eph.LIVE, delivery={"state": "verified"}), **fields})


@pytest.fixture
def town(store, monkeypatch):  # noqa: F811
    root, panes, launched = store
    board, now = Board(), time.time()
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: board)
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, actor=None: lambda *args: None)
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    settings(root)
    yielded(root, now)
    higher(root, now)
    return SimpleNamespace(root=root, board=board, launched=launched, now=now, panes=panes)


def change(root, name, edit):
    rec = eph.read(root, name)
    edit(rec)
    eph.write(root, rec)


def state(town):
    return eph.read(town.root, HAUL).get(hc.FIELD) or {}


def successors(town):
    """Every job or ticket for a haul member, other than the haul itself."""
    rows = [*eph.records(town.root, include_archive=True), *(t for _, t in eph.kept_tickets(town.root).values())]
    return [r for r in rows if r.get("name") != HAUL and r["item"] in ("it-b", "it-c")]


def drain(town):
    _st(town.root, "--drain")
    return successors(town)


def full(town):
    """No free slot, so a submitted ticket stays in the queue."""
    _rec(town.root, name=OTHER, item="it-x", now=town.now, state=eph.LIVE)


def nothing_queued(town):
    assert drain(town) == [] and town.launched == []
    assert not list(eph.queue_dir(town.root).glob("haul-continuation/*"))


# ------------------------------------------------------------ one successor

def test_the_named_member_resumes_once_after_the_higher_ticket_had_its_turn(town):
    (job,) = drain(town)
    assert (job["item"], job["repo"], job["harness"], job["priority"]) == ("it-b", "o/n", "claude", 3)
    assert job["hold"] is True and job["task_brief"] == "Offline tests only."
    assert job["spawned_by"] == "boss" and job["ticket"] == state(town)["ticket"]
    assert [card.name for card in town.launched] == [job["name"]]
    assert state(town)["state"] == hc.SUBMITTED
    # It changes nothing on the board's haul, label or priority.
    assert {call[0] for call in town.board.calls} <= {"show", "update"}
    assert not any({"priority", "add_labels", "remove_labels"} & set(call[2])
                   for call in town.board.calls if call[0] == "update")


def test_a_replay_starts_no_second_successor(town):
    (job,) = drain(town)
    assert len(drain(town)) == 1
    # Not after its end either, and not when the switch now names another member.
    eph.record_result(town.root, job["name"], "blocked", "stop", "report", time.time())
    change(town.root, job["name"], lambda rec: rec.update(state=eph.DONE))
    assert len(drain(town)) == 1
    settings(town.root, dict(GRANT, member="it-c"))
    assert [row["item"] for row in drain(town)] == ["it-b"]


def test_a_full_pool_queues_it_at_its_own_priority(town):
    full(town)
    (ticket,) = drain(town)
    assert (ticket["state"], ticket["priority"], ticket["item_priority"]) == (eph.QUEUED, 3, 3)
    assert not {"despite_live", "preflight_overrides", "allow_root", "raised"} & {
        key for key, value in ticket.items() if value}
    assert town.launched == [] and len(drain(town)) == 1


def test_overrides_and_root_of_the_haul_do_not_pass_to_the_member(town):
    full(town)
    change(town.root, HAUL, lambda rec: rec.update(
        allow_root={"reason": "disk", "by": "boss"}, preflight_overrides={"host": "busy"},
        despite_live={"reason": "slice"}))
    (ticket,) = drain(town)
    assert not any(ticket.get(key) for key in ("allow_root", "preflight_overrides", "despite_live"))


def test_a_real_yield_writes_every_receipt_this_needs(bound_store, monkeypatch):  # noqa: F811
    run = _yielded_haul(bound_store, monkeypatch)
    bound_store[1].verified_actor = "boss"
    eph.teardown(run.root, run.name, kill_session=lambda _: None)
    grant = dict(GRANT, job=run.name)
    with pytest.raises(hc.Unproved, match="hold was not read back"):
        hc.receipts(eph.read(run.root, run.name), grant)
    change(run.root, run.name, lambda rec: rec["end_publication"].update(hold={"set": True}))
    rec = eph.read(run.root, run.name)
    assert hc.receipts(rec, grant)["id"] == "it-b"
    assert hc._yielded_to(rec)["item"] == "it-p0"


def test_a_yield_records_the_ticket_it_made_room_for(haul_pool):  # noqa: F811
    haul_pool.queue(2, 0)
    haul_pool.report()
    named = haul_pool.rec["bound_haul"]["yielded_to"]
    assert named["item"] == "it-q1" and named["ticket"] == "q-000000000001"


def test_a_haul_that_goes_on_names_no_higher_work(haul_pool):  # noqa: F811
    haul_pool.queue(2)
    haul_pool.report()
    assert "yielded_to" not in haul_pool.rec["bound_haul"]


# ------------------------------------------------------- off, and no authority

def test_off_by_default_reads_and_writes_nothing(town):
    assert config.Ephemeral().haul_continuation is None
    settings(town.root, None)
    before = (eph._path(town.root, HAUL)).read_bytes()
    nothing_queued(town)
    assert not hc.waiting(town.root)
    assert (eph._path(town.root, HAUL)).read_bytes() == before and town.board.calls == []


@pytest.mark.parametrize("grant", [
    {}, {**GRANT, "authorized": False}, {**GRANT, "authorized": "yes"}, {**GRANT, "member": ""},
    {**GRANT, "member": ["it-b", "it-c"]}, {**GRANT, "job": "boss/../x"}, {**GRANT, "member": "it-h"},
    {**GRANT, "extra": 1}, {k: v for k, v in GRANT.items() if k != "job"}])
def test_an_incomplete_authority_is_refused_as_configuration(tmp_path, grant):
    settings(tmp_path, grant)
    with pytest.raises(config.ConfigError, match="haul_continuation"):
        config.load(tmp_path)


@pytest.mark.parametrize("grant", [dict(GRANT, haul="it-z"), dict(GRANT, job=HIGHER), dict(GRANT, job=OTHER),
                                   dict(GRANT, member="it-z"), dict(GRANT, member="it-a")])
def test_an_authority_for_something_else_covers_nothing(town, grant):
    settings(town.root, grant)
    nothing_queued(town)


# ------------------------------------------------------------ missing receipts

def _group(**fields):
    return lambda rec: rec["bound_haul"].update(fields)


@pytest.mark.parametrize("edit", [
    # No yield.
    _group(handoff="context", reason="context"), _group(reason="failing"),
    lambda rec: rec["result"].update(verdict="blocked"), lambda rec: rec["result"].update(cause="timeout"),
    lambda rec: rec.pop("bound_haul"),
    # Finish and release.
    _group(finished=None), lambda rec: rec.update(state=eph.ENDING), lambda rec: rec.pop("torn_down_at"),
    # Publication and its hold.
    lambda rec: rec["publication"].update(verified=False), lambda rec: rec["publication"].update(head="b" * 40),
    lambda rec: rec["end_publication"].update(state="pushed"), lambda rec: rec["end_publication"].update(pr=8),
    lambda rec: rec["end_publication"].pop("hold"),
    lambda rec: rec["end_publication"].update(hold={"set": False, "controller": "queued", "draft": True}),
    lambda rec: rec.update(publication_refusal="no"), _group(undelivered=True), _group(partial=True),
    # Checkpoint and an untouched member.
    lambda rec: rec["bound_haul"]["members"][1].pop("checkpoint_comment"),
    lambda rec: rec["bound_haul"]["members"][1].update(base=HEAD),
    lambda rec: rec["bound_haul"]["members"][1].update(outcome="blocked"),
    lambda rec: rec["bound_haul"]["actuals"]["members"][1].update(outcome="failed"),
    _group(actuals=None), _group(members="torn"),
    # Who it yielded to.
    lambda rec: rec["bound_haul"].pop("yielded_to"), _group(yielded_to={"item": "it-p0"}),
    lambda rec: rec.update({hc.FIELD: "torn"}),
])
def test_a_receipt_that_does_not_prove_it_queues_nothing(town, edit):
    change(town.root, HAUL, edit)
    nothing_queued(town)
    assert not hc.waiting(town.root)


@pytest.mark.parametrize("edit", [
    lambda rec: rec.update(ticket="q-" + "e" * 12),                 # another job on that item
    lambda rec: rec.update(item="it-y"),
    lambda rec: rec.update(delivery={"state": "unknown"}),          # reserved, never started
    lambda rec: rec.update(delivery={"state": "failed"}),
    lambda rec: rec.update(spawned_at=rec["spawned_at"] - 3600),    # before the yield
    lambda rec: rec.update(state=eph.DONE, result=dict(verdict="failed", cause="launch requeued", at=1)),
])
def test_it_waits_until_the_named_higher_ticket_had_its_turn(town, edit):
    done = eph.read(town.root, HIGHER)
    change(town.root, HIGHER, edit)
    nothing_queued(town)
    assert state(town) == {}
    eph.write(town.root, done)
    assert hc.waiting(town.root) and len(drain(town)) == 1


def test_a_higher_item_without_a_ticket_is_proved_by_its_task_job(town):
    change(town.root, HAUL, lambda rec: rec["bound_haul"]["yielded_to"].pop("ticket"))
    change(town.root, HIGHER, lambda rec: rec.update(job="review", ticket=None))
    nothing_queued(town)
    change(town.root, HIGHER, lambda rec: rec.update(job="task"))
    assert len(drain(town)) == 1


@pytest.mark.parametrize("data", [dict(state="running"), dict(state="ready"), dict(job=OTHER), dict(job=None), dict(reason="context"),
                                  dict(id="it-z"), dict(repository="o/other"), dict(members=[])])
def test_the_board_must_still_show_the_same_released_haul(town, data):
    town.board.data.update(data)
    nothing_queued(town)


@pytest.mark.parametrize("what", ["haul", "item", "comments"])
def test_an_unreadable_board_is_unknown_and_asked_again(town, what):
    town.board.fail = (what,)
    nothing_queued(town)
    assert state(town) == {}
    town.board.fail = ()
    assert len(drain(town)) == 1


def test_a_damaged_ledger_row_could_hide_a_successor(town):
    (eph.ledger_dir(town.root) / f"{OTHER}.json").write_text("{torn")
    nothing_queued(town)


# ------------------------------------------------------------- checkpoint, holds

@pytest.mark.parametrize("newer", [
    (OTHER, NOTE), (HAUL, NOTE + " edited"), ("stranger", bound_haul.CHECKPOINT_PREFIX + "start over")])
def test_a_stale_checkpoint_ends_it(town, newer):
    town.board.comments["it-b"].append(newer)
    nothing_queued(town)
    assert state(town)["state"] == hc.STOPPED
    town.board.comments["it-b"].pop()
    nothing_queued(town)
    assert any("haul continuation stopped" in text for text in eph.render(eph.records(town.root), time.time()))


def test_an_ordinary_newer_comment_does_not(town):
    town.board.comments["it-b"].append(("boss", "still wanted"))
    assert len(drain(town)) == 1


def test_a_missing_checkpoint_comment_waits(town):
    town.board.comments["it-b"] = []
    nothing_queued(town)
    assert state(town) == {}


@pytest.mark.parametrize("fields", [
    dict(labels=("hold",)), dict(labels=("parked",)), dict(status="blocked"), dict(open_blockers=("it-a",)),
    dict(status="deferred"), dict(defer_until="2999-01-01T00:00:00Z"), dict(unreadable_deps=1),
    dict(priority=None), dict(assignee="ian"), dict(status="in_progress")])
def test_another_hold_or_claim_on_the_member_is_respected(town, fields):
    free = town.board.items["it-b"]
    town.board.items["it-b"] = replace(free, **fields)
    nothing_queued(town)
    assert state(town) == {}
    town.board.items["it-b"] = free
    assert len(drain(town)) == 1


def test_a_closed_member_ends_it(town):
    town.board.items["it-b"] = replace(town.board.items["it-b"], status="closed")
    nothing_queued(town)
    assert state(town)["state"] == hc.STOPPED


@pytest.mark.parametrize("pool", ["draining", "off"])
def test_a_pool_that_takes_no_work_gets_none(town, pool):
    if pool == "off":
        path = town.root / "shantytown.toml"
        path.write_text(path.read_text().replace("max_agents = 2", "max_agents = 0"))
    else:
        eph.set_pool(town.root, actor="boss", now=time.time(), draining=True)
    nothing_queued(town)


# ------------------------------------------------------------ other claimants

@pytest.mark.parametrize("kind", ["job", "ended", "haul", "ticket", "cancelled"])
def test_whoever_took_the_member_first_keeps_it(town, kind):
    if kind in ("job", "ended", "haul"):
        _rec(town.root, name=OTHER, item="it-g" if kind == "haul" else "it-b", repo="o/n", now=town.now,
             state=eph.DONE if kind == "ended" else eph.LIVE,
             **({"bound_members": ["it-b", "it-d"]} if kind == "haul" else {}))
    else:
        ticket = eph.ticket_for(eph.Request("task", "it-b", repo="o/n"), harness="claude", priority=1,
                                requester="boss", now=town.now, not_before=town.now + 9999)
        with eph.lock(town.root):
            eph.enqueue(town.root, ticket)
            if kind == "cancelled":
                eph.cancel(town.root, ticket["id"], "boss", town.now)
    before = len(successors(town))
    assert len(drain(town)) == before and town.launched == []
    assert state(town)["state"] == hc.STOPPED


def test_a_claimant_that_arrives_during_the_board_reads_wins(town):
    def race():
        town.board.after_read = lambda: None
        _rec(town.root, name=OTHER, item="it-b", repo="o/n", now=town.now, state=eph.LIVE)
    town.board.after_read = race
    assert [row["name"] for row in drain(town)] == [OTHER]
    assert state(town)["state"] == hc.STOPPED


@pytest.mark.parametrize("grant", [None, dict(GRANT, member="it-c")])
def test_an_authority_changed_during_the_board_reads_queues_nothing(town, grant):
    def withdraw():
        town.board.after_read = lambda: None
        settings(town.root, grant)
    town.board.after_read = withdraw
    hc_line = cli._drain_haul_continuation
    hc_line(SimpleNamespace(root=town.root), config.load(town.root).ephemeral)
    assert successors(town) == [] and state(town) == {}


# --------------------------------------------------------------------- crashes

class Killed(BaseException):
    """The process dies here: no handler of the code under test may run on it."""


def crash(town, monkeypatch, where):
    """Die at one step of the submission, then come back as a new process."""
    from pathlib import Path
    with monkeypatch.context() as patch:
        saves, real_save, real_move = [], hc._save, Path.replace

        def save(root, rec, **fields):
            saves.append(fields["state"])
            if where == "before-intent" or (where == "after-enqueue" and fields["state"] == hc.SUBMITTED):
                raise Killed
            real_save(root, rec, **fields)

        def move(path, target):
            if path.parent.name == "haul-continuation" and where == "before-enqueue":
                raise Killed
            return real_move(path, target)
        patch.setattr(hc, "_save", save)
        patch.setattr(Path, "replace", move)
        with pytest.raises(Killed):
            _st(town.root, "--drain")


@pytest.mark.parametrize("where", ["before-intent", "before-enqueue", "after-enqueue"])
def test_a_crash_ends_in_exactly_one_successor(town, monkeypatch, where):
    full(town)
    crash(town, monkeypatch, where)
    assert len(eph.tickets(town.root)) == (where == "after-enqueue")
    (ticket,) = drain(town)
    assert state(town)["state"] == hc.SUBMITTED and state(town)["ticket"] == ticket["id"]
    assert len(drain(town)) == 1


def test_a_crash_after_the_enqueue_finds_the_job_it_became(town, monkeypatch):
    crash(town, monkeypatch, "after-enqueue")
    real = hc.advance
    monkeypatch.setattr(hc, "advance", lambda *a, **k: "")          # a drain that launches first
    (job,) = drain(town)
    monkeypatch.setattr(hc, "advance", real)
    assert drain(town) == [job] or len(successors(town)) == 1
    assert state(town)["state"] == hc.SUBMITTED and len(town.launched) == 1


def test_an_ambiguous_delivery_is_never_repeated(town, monkeypatch):
    full(town)
    crash(town, monkeypatch, "after-enqueue")
    (ticket,) = eph.tickets(town.root)
    eph._ticket_path(town.root, ticket["id"]).unlink()              # no ticket, no job, no slot file
    nothing_queued(town)
    assert state(town)["state"] == hc.STOPPED and "UNKNOWN" in state(town)["reason"]
    nothing_queued(town)


@pytest.mark.parametrize("gone", ["authority", "hold"])
def test_a_crash_before_the_enqueue_does_not_outlive_a_changed_fact(town, monkeypatch, gone):
    crash(town, monkeypatch, "before-enqueue")
    if gone == "authority":
        settings(town.root, None)
    else:
        town.board.items["it-b"] = replace(town.board.items["it-b"], labels=("hold",))
    assert drain(town) == [] and town.launched == []


# ------------------------------------------------------- between queue and launch

def _queued_then(town):
    """Queue the ticket behind a full pool, then free the slot."""
    full(town)
    (ticket,) = drain(town)
    change(town.root, OTHER, lambda rec: rec.update(state=eph.DONE))
    return ticket


def test_the_queued_ticket_launches_when_a_slot_frees(town):
    ticket = _queued_then(town)
    (job,) = drain(town)
    assert job["ticket"] == ticket["id"] and job["request_id"] == ticket["request_id"]


@pytest.mark.parametrize("fact, kept", [
    ("withdrawn", False), ("other-member", False), ("checkpoint", False), ("claimed", False),
    ("comments-unread", True), ("held", True)])
def test_the_launch_proves_it_again(town, fact, kept):
    ticket = _queued_then(town)
    if fact in ("withdrawn", "other-member"):
        settings(town.root, None if fact == "withdrawn" else dict(GRANT, member="it-c"))
    elif fact == "checkpoint":
        town.board.comments["it-b"].append((OTHER, NOTE))
    elif fact == "comments-unread":
        town.board.fail = ("comments",)
    else:
        town.board.items["it-b"] = replace(town.board.items["it-b"], **(
            dict(assignee="ian") if fact == "claimed" else dict(labels=("hold",))))
    drain(town)
    assert town.launched == [] and [t["id"] for t in eph.tickets(town.root)] == [ticket["id"]] * kept
    settings(town.root)
    assert len(drain(town)) == 1 or kept                            # a dropped one is not queued again
    assert len(successors(town)) == 1


def test_kick_drain_starts_a_drain_only_when_the_ledger_proves_it(store, monkeypatch):  # noqa: F811
    root, started, now = store[0], [], time.time()
    settings(root)
    monkeypatch.setattr(eph.subprocess, "Popen", lambda argv, **k: started.append(argv) or SimpleNamespace(pid=1))
    yielded(root, now)
    eph.kick_drain(root)
    assert started == []
    higher(root, now)
    eph.kick_drain(root)
    assert len(started) == 1


@pytest.mark.parametrize("broken", ["pool", "stop"])
def test_a_continuation_that_breaks_never_stops_the_queue(town, monkeypatch, broken):
    def fail(*args, **kwargs):
        raise OSError("disk full")
    if broken == "pool":
        real, asked = eph.pool_state, []
        monkeypatch.setattr(eph, "pool_state", lambda *a, **k: (
            real(*a, **k) if asked or asked.append(1) else fail()))
    else:
        town.board.items["it-b"] = replace(town.board.items["it-b"], status="closed")
        monkeypatch.setattr(hc, "_save", fail)
    cli._drain_haul_continuation(SimpleNamespace(root=town.root), config.load(town.root).ephemeral)
    assert successors(town) == []
