"""Who hears of queued jobs that wait because their work item cannot be read.

Everything runs through the two commands that run in production, the queue drain and the
tend reap pass, with a simulated clock, board and panes. A notice counts only when it
reached a person: typed into the session, or handed over by the Stop hook's event queue."""
from __future__ import annotations

from collections import Counter
import copy
import json
import re
import subprocess
import time

import pytest

from shantytown import cli, config, ephemeral as eph, notify, stop_event, tmux
from shantytown.events import FilesEvents
from shantytown.protocols import SubmissionObserved

from test_ephemeral import NOW, _rec, store  # noqa: F401
from test_result_delivery import AWAY, Board, board  # noqa: F401

MIN, HOUR, DAY = 60, 3600, 86400


class World:
    """One host: its clock, its queue, its board and the people who order jobs."""

    def __init__(self, root, panes, board, monkeypatch):
        self.root, self.panes, self.board, self.patch = root, panes, board, monkeypatch
        self.now, self.args = NOW, {}
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(eph, "kick_drain", lambda *a, **kw: False)
        real = Board._bd_in

        def answer(this, repo, *args, **kw):
            verb = this._translate(args)[0]
            item = next((str(v) for v in args if str(v) in self.lost), None)
            if self.shut or item or (self.no_comments and verb == "comments"):
                this.calls.append(verb)
                return subprocess.CompletedProcess(
                    args, 5, json.dumps({"error": {"code": "REFUSED", "message": AWAY}}), "sd: " + AWAY)
            return real(this, repo, *args, **kw)
        monkeypatch.setattr(Board, "_bd_in", answer)
        self.shut, self.lost, self.no_comments, self.busy = False, set(), False, False
        for name, role in (("ann", "lead"), ("ben", "lead"), ("cal", "worker")):
            self.card(name, role=role)
        panes._live |= {"st-boss", "st-ann", "st-ben", "st-cal"}
        self.toml()

    def card(self, name, **fields):
        (self.root / "crew" / f"{name}.json").write_text(json.dumps(
            dict(role="lead", pane=f"st-{name}", reports_to="boss") | fields))

    def toml(self, **keys):
        values = dict(max_agents=40, unattended="false", recruit="false",
                      require_verified_identity="true") | keys
        (self.root / "shantytown.toml").write_text(
            "[ephemeral]\n" + "".join(f"{k} = {v}\n" for k, v in values.items()))

    def order(self, count=1, by="ann", first=1, **fields):
        out = []
        for n in range(first, first + count):
            self.board.put(f"it-{n}")
            ticket = eph.ticket_for(eph.Request(job="task", item=f"it-{n}", repo="o/n"), harness="claude",
                                    priority=2, requester=by, now=self.now, token=lambda n=n: f"{n:012x}")
            with eph.lock(self.root):
                eph.enqueue(self.root, ticket | fields)
            out.append(ticket["id"])
        return out

    def command(self, flag):
        """Building st's whole argument parser for each of some hundred passes is slow."""
        if flag not in self.args:
            self.args[flag] = cli._parse_args(["--root", str(self.root), "agent", "spawn", flag])
            self.args[flag].root = self.root
        return copy.copy(self.args[flag])

    def drain(self):
        cli._cmd_spawn(self.command("--drain"))

    def tend(self):
        """The reap as `st fleet tend` runs it."""
        cli._spawn_reap(self.command("--reap"), quiet=True, reclaim=False)

    def run(self, seconds, every=None):
        """Time passes: a drain and a tend pass every few minutes, as on a real host."""
        every = every or (5 * MIN if seconds <= 90 * MIN else 20 * MIN)
        end = self.now + seconds
        while self.now < end:
            self.now = min(end, self.now + every)
            self.work()
            self.drain()
            self.tend()

    def full(self):
        """One slot, and a job at work in it."""
        self.toml(max_agents=1)
        self.panes._live.add("st-eph-task-aaaaaa")
        self.busy = True
        self.work()

    def work(self):
        if self.busy:       # written afresh, so that it never counts as idle
            _rec(self.root, name="eph-task-aaaaaa", item="it-busy", state=eph.LIVE,
                 now=self.now, deadline=self.now + 99 * DAY)

    def owed(self):
        return list(json.loads((self.root / "ephemeral" / "unread-waits.json").read_text())["owed"].values())

    def typed(self):
        return [(pane.removeprefix("st-"), text) for pane, text in self.panes.sent
                if "[st spawn queue]" in text]

    def heard(self, word="") -> Counter:
        """Notices per person over both ways. Empties the event queue, as the Stop hooks of
        the administrator and the leads do. A worker has no such hook."""
        for name in ("boss", "ann", "ben"):
            for event in FilesEvents(self.root / "events").drain(
                    name, lambda e: e.reason == "ephemeral-queue-wait"):
                self.panes.sent.append((f"st-{name}", "[st spawn queue] " + event.detail))
        return Counter(name for name, text in self.typed() if word in text)

    def text(self, name, word=""):
        [text] = [t for n, t in self.typed() if n == name and word in t]
        return text

    def ttl(self) -> int:
        return sum(json.loads(p.read_text())["reason"] == "ephemeral-queue-ttl"
                   for p in (self.root / "events").glob("ev-*.json"))


@pytest.fixture
def world(store, board, monkeypatch):  # noqa: F811
    root, panes, _launched = store
    return World(root, panes, board, monkeypatch)


WAITS, TOGETHER, MOVES = " waits: ", "wait for one reason", " that waited because "


# --- 1: one job ---------------------------------------------------------------------------

def test_the_requester_of_one_job_hears_after_an_hour_and_once(world):
    world.shut = True
    [ticket] = world.order(by="ann")
    world.run(HOUR)
    assert world.heard() == {}
    world.run(2 * HOUR)
    assert world.heard() == {"ann": 1}
    text = world.text("ann")
    for part in (ticket, "it-1", "cannot read its work item", "starts by itself",
                 time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(NOW + 5 * MIN))):
        assert part in text
    assert world.ttl() == 0


def test_two_jobs_are_two_single_notices_and_one_closing_each(world):
    world.shut = True
    world.order(by="ann")
    world.order(by="ben", first=2)
    world.run(3 * HOUR)
    assert world.heard() == {"ann": 1, "ben": 1} == world.heard(WAITS)
    world.shut = False
    world.run(HOUR)
    assert world.heard(MOVES) == {"ann": 1, "ben": 1} and sum(world.heard().values()) == 4
    assert "1 queued job that waited" in world.text("ann", MOVES) and "1 started" in world.text("ann", MOVES)


def test_the_time_runs_from_the_first_failure_also_over_a_launch_that_fails_later(world, monkeypatch):
    """The item answers the claim and not the launch: the other place where a job waits."""
    [ticket] = world.order()
    monkeypatch.setattr(Board, "show_with_comments",
                        lambda self, item: (_ for _ in ()).throw(LookupError(AWAY)))
    world.run(HOUR)
    assert "UNKNOWN at launch" in eph.read_ticket(world.root, ticket)["held"]
    assert world.heard() == {}
    world.run(10 * MIN)
    assert world.heard() == {"ann": 1}


def test_unread_comments_are_a_reason_of_their_own(world, monkeypatch):
    from shantytown import job_context
    monkeypatch.setattr(job_context, "complete_comments", lambda raw: None)
    world.no_comments = True
    world.order()
    world.run(70 * MIN)
    assert "cannot read the comments of its work item" in world.text("ann")
    world.no_comments = False
    world.run(20 * MIN)
    assert world.heard() == {"ann": 2}


# --- 2: many jobs -------------------------------------------------------------------------

@pytest.mark.parametrize("count", [3, 20])
def test_many_jobs_make_one_joint_notice_per_person_and_one_closing(world, count):
    world.shut = True
    world.order(count - 1, by="ann")
    world.order(1, by="ben", first=count)
    world.run(35 * MIN)
    assert world.heard() == {}                                    # the first failure was 5 minutes in
    world.run(5 * HOUR)
    assert world.heard() == {"boss": 1, "ann": 1, "ben": 1} == world.heard(TOGETHER)
    assert f"{count} queued jobs wait" in world.text("boss")
    assert world.ttl() == 0                                       # past 4 hours, and already told
    world.shut = False
    if count == 20:
        world.full()
    world.run(HOUR)
    assert world.heard(MOVES) == {"boss": 1, "ann": 1, "ben": 1} and sum(world.heard().values()) == 6
    says = "0 started, 20 can be read" if count == 20 else "3 started, 0 can be read"
    assert f"{count} queued jobs" in world.text("ben", MOVES) and says in world.text("ben", MOVES)


def test_later_jobs_bring_no_new_notice_and_count_in_the_closing_one(world):
    world.shut = True
    world.order(3, by="ann")
    world.run(40 * MIN)
    world.order(4, by="ann", first=4)
    world.run(5 * HOUR)
    assert world.heard() == {"boss": 1, "ann": 1}
    world.shut = False
    world.full()
    world.run(HOUR)
    assert "7 queued jobs" in world.text("ann", MOVES) and sum(world.heard().values()) == 4


def test_a_later_requester_who_heard_nothing_gets_the_joint_notice_once(world):
    world.shut = True
    world.order(3, by="ann")
    world.run(40 * MIN)
    world.order(5, by="ben", first=4)
    world.run(3 * HOUR)
    assert world.heard() == {"boss": 1, "ann": 1, "ben": 1} == world.heard(TOGETHER)


def test_a_single_job_keeps_the_notice_after_four_hours(world):
    world.shut = True
    world.order()
    world.run(5 * HOUR)
    assert world.heard() == {"ann": 1} and world.ttl() == 1


def test_two_reasons_at_once_are_never_added_up(world, monkeypatch):
    """Two jobs whose item and two whose comments cannot be read are no group of four."""
    from shantytown import job_context
    real = job_context.complete_comments
    monkeypatch.setattr(job_context, "complete_comments",
                        lambda raw: None if raw["id"] in ("it-3", "it-4") else real(raw))
    world.no_comments, world.lost = True, {"it-1", "it-2"}
    world.order(2, by="ann")
    world.order(2, by="ben", first=3)
    world.run(3 * HOUR)
    assert world.heard() == {"ann": 2, "ben": 2} == world.heard(WAITS)
    world.order(1, by="ann", first=5)
    world.lost |= {"it-5"}
    world.run(3 * HOUR)
    # The third job of the first reason makes that group, and only that one.
    assert world.heard(TOGETHER) == {"boss": 1, "ann": 1}
    assert "the comments" not in world.text("boss") and "3 queued jobs" in world.text("boss")


def test_a_job_that_waits_for_a_slot_is_no_part_of_it(world):
    world.full()
    world.order(5)
    world.shut = True
    world.run(3 * HOUR)
    assert len(eph.tickets(world.root)) == 5
    assert world.heard() == {}


# --- 3: moving again ----------------------------------------------------------------------

def test_a_board_that_goes_back_and_forth_sends_one_pair(world):
    world.order(3, by="ann")
    for _ in range(12):
        world.shut = True
        world.run(10 * MIN)
        world.shut = False
        world.full()                        # it answers, and no job can take its chance
        world.now += 2 * MIN
        world.tend()
        world.toml()
    assert world.heard() == {"boss": 1, "ann": 1} == world.heard(TOGETHER)
    world.full()
    world.run(HOUR)
    assert world.heard(MOVES) == {"boss": 1, "ann": 1} and sum(world.heard().values()) == 4
    assert "0 started, 3 can be read again" in world.text("ann", MOVES)


def test_the_item_must_answer_for_ten_minutes(world):
    world.shut = True
    world.order()
    world.run(70 * MIN)
    world.full()
    world.shut = False
    world.run(10 * MIN)
    assert world.heard(MOVES) == {}
    world.run(5 * MIN)
    assert world.heard(MOVES) == {"ann": 1}


def test_a_short_gap_that_nobody_heard_of_closes_in_silence(world):
    world.shut = True
    world.order(3)
    world.run(20 * MIN)
    world.shut = False
    world.run(2 * HOUR)
    assert world.heard() == {}


def test_one_item_that_stays_unreadable_does_not_hold_back_the_closing_notice(world):
    world.shut = True
    world.order(4, by="ann")
    world.run(HOUR)
    world.shut, world.lost = False, {"it-4"}
    world.run(50 * MIN)
    assert world.heard(MOVES) == {}
    world.run(30 * MIN)
    assert world.heard(MOVES) == {"boss": 1, "ann": 1} and "1 still wait: " in world.text("ann", MOVES)
    world.lost = set()
    world.run(HOUR)                     # the last one is still announced to its requester
    assert world.heard(MOVES) == {"boss": 1, "ann": 2}


# --- 4: the age limit ---------------------------------------------------------------------

def test_the_requester_is_warned_a_day_before_the_drop_and_told_of_it(world):
    world.shut = True
    [ticket] = world.order()
    world.run(70 * MIN)
    world.now = NOW + 6 * DAY - 2 * HOUR
    world.tend()
    assert world.heard("dropped") == {}
    world.run(HOUR)
    assert world.now <= NOW + 7 * DAY - DAY                      # at least one day is left
    assert world.heard("will be dropped") == {"ann": 1}
    world.run(30 * MIN)
    assert world.heard("will be dropped") == {"ann": 1}
    assert f"st agent spawn --requeue {ticket}" in world.text("ann", "will be dropped")
    world.now = NOW + 7 * DAY + MIN
    for _ in range(3):
        world.drain()
        world.tend()
    assert eph.tickets(world.root) == []
    assert world.heard("dropped after") == {"ann": 2}            # the warning names the limit too
    assert f"st agent spawn --requeue {ticket}" in world.text("ann", "job dropped after")
    world.run(DAY + HOUR, every=6 * HOUR)
    assert world.heard() == {"ann": 3}


def test_a_drop_whose_record_cannot_be_read_yet_is_told_later(world):
    world.shut = True
    [ticket] = world.order()
    world.run(10 * MIN)
    world.now = NOW + 7 * DAY + MIN
    world.drain()
    kept = eph.kept_path(world.root, ticket)
    text = kept.read_text()
    kept.write_text("{")
    world.tend()
    assert world.heard() == {}
    kept.write_text(text)
    world.tend()
    world.tend()
    assert world.heard("job dropped after") == world.heard() == {"ann": 1}


def test_twenty_jobs_of_one_person_are_one_warning_and_one_drop_notice(world):
    world.shut = True
    world.order(20)
    world.run(40 * MIN)
    world.now = NOW + 6 * DAY - HOUR
    world.tend()
    world.now = NOW + 7 * DAY + MIN
    world.drain()
    world.tend()
    assert world.heard("will be dropped") == world.heard("jobs dropped after") == {"ann": 1}
    assert world.heard() == {"boss": 1, "ann": 3}


def test_the_administrator_hears_of_its_own_drop_from_the_startup_incident_alone(world):
    world.shut = True
    world.order(by="boss")
    world.run(10 * MIN)
    world.now = NOW + 7 * DAY + MIN
    world.drain()
    world.tend()
    assert world.heard("dropped after") == {}
    assert [e.reason for e in FilesEvents(world.root / "events").pending("boss")
            if e.item == "it-1"] == ["ephemeral-startup-failed"]


def test_no_age_limit_gives_no_warning(world):
    world.toml(queue_age_limit_hours=0)
    world.shut = True
    world.order()
    world.run(70 * MIN)
    world.now = NOW + 30 * DAY
    world.tend()
    assert world.heard() == {"ann": 1}


# --- the notice itself --------------------------------------------------------------------

def test_a_board_that_refuses_reads_and_writes_cannot_lose_or_repeat_a_notice(world):
    world.shut = True
    world.panes._live -= {"st-ann", "st-cal"}
    world.order(by="ann")
    world.order(by="cal", first=2)
    world.run(2 * HOUR)
    # Neither session is there. The lead's Stop hook finds the notice in the event queue.
    # A worker has no such hook, so its notice waits for the session.
    assert world.typed() == [] and {n["to"] for n in world.owed()} == {"ann", "cal"}
    world.panes._live |= {"st-ann", "st-cal"}
    world.run(30 * MIN)
    assert world.heard() == {"ann": 1, "cal": 1}
    world.run(HOUR)
    assert world.heard() == {"ann": 1, "cal": 1} and world.owed() == []
    assert "comment" not in world.board.calls and "create" not in world.board.calls


def test_a_failed_write_of_the_event_queue_is_tried_again(world, monkeypatch):
    world.shut = True
    world.panes._live -= {"st-ann"}
    world.order()
    with monkeypatch.context() as broken:
        broken.setattr(FilesEvents, "persist", lambda self, **kw: (_ for _ in ()).throw(OSError("full")))
        world.run(70 * MIN)
    assert world.heard() == {}
    world.run(5 * MIN)
    assert world.heard() == {"ann": 1}
    world.run(HOUR)
    assert world.heard() == {"ann": 1}


@pytest.mark.parametrize("error", [tmux.PaneSubmissionUnverified("submission not confirmed"),
                                   tmux.PaneSubmissionUnverified("busy Codex"), OSError("killed")])
def test_an_unconfirmed_line_is_neither_repeated_nor_counted_as_sent(world, monkeypatch, capsys, error):
    world.shut = True
    world.order()
    sends = []

    def send(pane, text):
        sends.append((pane, text))
        raise error
    monkeypatch.setattr(world.panes, "send", send)
    world.run(2 * HOUR)
    assert len(sends) == 1 and world.heard() == {}               # not in the event queue either
    capsys.readouterr()
    world.tend()
    assert "queue wait notice to ann: typed, arrival UNKNOWN" in capsys.readouterr().err
    # The proof comes late: the program's own record of exactly this text in this session.
    pane, text = sends[0]
    import hashlib
    monkeypatch.setattr(world.panes, "observed_submission", lambda *a: SubmissionObserved(
        pane, hashlib.sha256(text.encode()).hexdigest()), raising=False)
    world.tend()
    assert "UNKNOWN" in capsys.readouterr().err                  # which process it was is not known
    from shantytown import unread_waits
    with unread_waits._state(world.root) as state:
        [notice] = state["owed"].values()
        notice["typed"] = {"pane": pane, "session": 1, "created": 1, "runtime": "r"}
    world.tend()
    assert "queue wait notice" not in capsys.readouterr().err
    assert len(sends) == 1


def test_a_process_that_dies_while_it_types_does_not_type_again(world, monkeypatch):
    world.shut = True
    world.order()
    with monkeypatch.context() as dying:
        dying.setattr(notify, "push_to_own_pane", lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            world.run(2 * HOUR)
    world.run(HOUR)
    assert world.heard() == {}


def test_a_stop_hook_shows_the_text_and_never_calls_a_ticket_an_agent(world, capsys):
    world.shut = True
    world.panes._live -= {"st-ann"}
    [ticket] = world.order()
    world.run(70 * MIN)
    capsys.readouterr()
    stop_event._drain(FilesEvents(world.root / "events"), "ann")
    reason = json.loads(capsys.readouterr().out)["reason"]
    assert ticket in reason and "starts by itself" in reason
    assert "agent(s)" not in reason


def test_the_wait_survives_a_restart(world):
    """Nothing is kept in memory: every pass here is a command of its own. The file alone
    carries the first failure and what was told, also over a gap with the host off."""
    world.shut = True
    world.order()
    world.run(30 * MIN)
    saved = (world.root / "ephemeral" / "unread-waits.json").read_text()
    world.now += 40 * MIN
    world.tend()
    assert world.heard() == {"ann": 1}
    assert json.loads(saved)["waits"]["q-000000000001"]["since"] == NOW + 5 * MIN


def test_a_damaged_file_is_said_and_kept(world, capsys):
    path = world.root / "ephemeral" / "unread-waits.json"
    world.shut = True
    world.order()
    world.run(5 * MIN)
    path.write_text("{")
    capsys.readouterr()
    world.run(5 * MIN)
    err = capsys.readouterr().err
    assert "queue wait notices unproved" in err and "not recorded" in err and path.read_text() == "{"


# --- who ----------------------------------------------------------------------------------

@pytest.mark.parametrize("by, hears", [
    ("operator", "boss"), ("gone", "boss"), ("boss", "boss"), ("ann", "ann"), ("cal", "cal"),
    ("eph-task-bbbbbb", "ben"), ("eph-task-cccccc", "boss")])
def test_who_hears_for_whom(world, by, hears):
    _rec(world.root, name="eph-task-bbbbbb", item="it-x", spawned_by="ben", now=NOW, deadline=NOW + DAY)
    world.shut = True
    world.order(by=by)
    world.run(70 * MIN)
    assert world.heard() == {hears: 1}


def test_a_paused_requester_is_answered_by_its_lead(world):
    world.card("cal", role="worker", reports_to="ben")
    world.toml(paused_agents='["cal"]')
    world.shut = True
    world.order(by="cal")
    world.run(70 * MIN)
    assert world.heard() == {"ben": 1}


# --- settings -----------------------------------------------------------------------------

def test_the_times_are_settings_with_the_ordered_defaults(tmp_path):
    policy = config.Ephemeral()
    assert (policy.unread_tell_minutes, policy.unread_joint_minutes, policy.unread_joint_count,
            policy.unread_settle_minutes, policy.queue_drop_warning_hours) == (60, 30, 3, 10, 24)
    toml = tmp_path / "shantytown.toml"
    toml.write_text("[ephemeral]\nunread_settle_minutes = 0\n")
    with pytest.raises(config.ConfigError, match="unread_settle_minutes must be an integer >= 1"):
        config.load(tmp_path)


def test_changed_settings_count(world):
    world.toml(unread_tell_minutes=10, unread_joint_count=0)
    world.shut = True
    world.order(4)
    world.run(20 * MIN)
    assert world.heard() == {"ann": 4} == world.heard(WAITS)


def test_a_waiting_job_costs_a_silent_board_few_reads(world):
    world.shut = True
    world.order(20)
    world.drain()
    world.full()
    world.now += 10 * MIN
    world.board.calls.clear()
    world.tend()
    assert 1 <= len(world.board.calls) <= 6
