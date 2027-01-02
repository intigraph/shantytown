"""One ticket or one job record exists at every moment of a launch."""
from __future__ import annotations

import time

import pytest

from shantytown import cli
from shantytown import ephemeral as eph
from shantytown.fleet_governor import CapacityWait
from test_ephemeral import _st, store  # noqa: F401
from test_launch_survival import Killed, quiet  # noqa: F401


def _queue(root, item="it-1"):
    ticket = eph.ticket_for(eph.Request("task", item, repo="o/n"), harness="codex",
                            priority=1, requester="boss", now=time.time())
    with eph.lock(root):
        eph.enqueue(root, ticket)
    return ticket


def _other_drain(root):
    """Another drain passes while the first one is still launching."""
    with eph.lock(root):
        return eph.claim_next(root, cap=0, now=time.time(), item_state=lambda _: "open")


@pytest.mark.parametrize("answer", [CapacityWait("busy"), "not admitted"])
def test_a_second_drain_during_a_launch_does_not_lose_the_ticket(quiet, monkeypatch, answer):  # noqa: F811
    root, _panes, launched, _ = quiet
    ticket = _queue(root)

    def governor(*_a):
        _other_drain(root)
        return answer
    monkeypatch.setattr(cli, "_spawn_governor_refusal", governor)
    _st(root, "--drain")
    assert not launched and eph.records(root) == []
    if isinstance(answer, CapacityWait):
        (kept,) = eph.tickets(root)
        assert kept["id"] == ticket["id"] and kept["state"] == eph.QUEUED
    else:
        assert eph.tickets(root) == []
        (gone,) = eph.dropped(root, time.time())
        assert gone["id"] == ticket["id"] and "not admitted" in gone["reason"]


# --- the launch stops ---------------------------------------------------------------

def _stop_after_grant(monkeypatch, error):
    """Stop between the grant and the final job record, where the work was lost."""
    from shantytown import grants
    real = grants.bind_job

    def bind(root, rec, *a, **k):
        real(root, rec, *a, **k)
        raise error
    monkeypatch.setattr(grants, "bind_job", bind)
    return lambda: monkeypatch.setattr(grants, "bind_job", real)


def _due(root):
    """The wait after a crash has passed."""
    with eph.lock(root):
        for ticket in eph.tickets(root):
            eph._put(root, dict(ticket, not_before=None))


def _custody(root):
    """The one place that holds the work: a ticket, or a record that can requeue it."""
    held = [t["id"] for t in eph.tickets(root) if t["state"] == eph.QUEUED]
    held += [r["relaunch"]["id"] for r in eph.live(root) if r["state"] == eph.LAUNCHING]
    return held


@pytest.mark.parametrize("error", [Killed(), RuntimeError("disk went away"), TimeoutError("limit")])
def test_a_launch_stopped_after_its_grant_is_queued_once_then_fails(quiet, monkeypatch, error):  # noqa: F811
    root, _panes, launched, _ = quiet
    comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, actor=None: lambda item, body: comments.append((item, body)))
    ticket = _queue(root)
    _stop_after_grant(monkeypatch, error)

    def drain():
        if isinstance(error, Killed):
            with pytest.raises(Killed):
                _st(root, "--drain")
        else:
            _st(root, "--drain")
    drain()
    assert _custody(root) == [ticket["id"]] and not launched
    if not isinstance(error, Killed):
        _st(root, "--drain")    # a fresh process queues it again, to wait
        assert str(error) in eph.tickets(root)[0]["held"] and eph.live(root) == []
        _due(root)
    drain()                     # the second launch of the same ticket
    _st(root, "--drain")        # and the pass that settles it
    assert eph.tickets(root) == [] and eph.live(root) == [] and not launched
    (rec,) = eph.records(root)
    assert rec["ticket"] == ticket["id"] and rec["result"]["verdict"] == "failed"
    if not isinstance(error, Killed):
        assert str(error) in rec["result"]["summary"]
    # The job's own ending reports to the item. The queue adds no second report.
    [(item, body)] = comments
    assert item == "it-1" and body.endswith(f"Evidence: {rec['report_evidence']['item']}.")


def test_a_stopped_launch_is_retried_and_then_launches_once(quiet, monkeypatch):  # noqa: F811
    root, _panes, launched, _ = quiet
    ticket = _queue(root)
    repair = _stop_after_grant(monkeypatch, RuntimeError("once"))
    _st(root, "--drain")
    _st(root, "--drain")        # the crash ended the first drain; this one recovers the launch
    (back,) = eph.tickets(root)
    assert back["recoveries"] == 1 and "once" in back["last_reason"]
    assert back["enqueued_at"] == ticket["enqueued_at"]
    repair()
    _due(root)
    for _ in range(3):          # replays find the job and launch nothing more
        assert _st(root, "--drain") == cli.OK
    (rec,) = eph.live(root)
    assert rec["state"] == eph.LIVE and rec["ticket"] == ticket["id"]
    assert len(launched) == 1 and eph.tickets(root) == []


def test_a_claim_lost_twice_comments_once_on_the_item(quiet, monkeypatch):  # noqa: F811
    root, _panes, _launched, _ = quiet
    comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, actor=None: lambda item, body: comments.append((item, body)))
    ticket = _queue(root)
    with eph.lock(root):
        eph._put(root, dict(ticket, state=eph.CLAIMED, claimed_by=999_999_999,
                            claimed_at=time.time(), recoveries=1))
    for _ in range(2):
        _st(root, "--drain")
    ((item, body),) = comments
    (gone,) = eph.dropped(root, time.time())
    assert "claimer died before launch 2 times" in gone["reason"]
    assert item == "it-1" and "startup failed" in body and "claimer died" not in body
    assert f"--requeue {ticket['id']}" in body


# --- UNKNOWN is reported, never requeued ----------------------------------------------

def test_an_unreadable_job_record_holds_the_ticket_and_says_so(quiet, capsys):  # noqa: F811
    root, _panes, launched, _ = quiet
    ticket = _queue(root)
    with eph.lock(root):
        eph._put(root, dict(ticket, state=eph.CLAIMED, claimed_by=999_999_999,
                            claimed_at=time.time() - 5))
    broken = eph.ledger_dir(root) / "eph-task-abcdef.json"
    broken.write_text("{")
    assert _st(root, "--drain") == cli.OK
    (held,) = eph.tickets(root)
    assert held["state"] == eph.CLAIMED and not launched
    capsys.readouterr()
    _st(root, "--list")
    assert "UNKNOWN: claimer gone, and job record eph-task-abcdef.json" in capsys.readouterr().out
    broken.unlink()
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 1 and eph.tickets(root) == []


def test_an_old_unreadable_record_does_not_hold_a_new_ticket(quiet):  # noqa: F811
    import os
    root, _panes, launched, _ = quiet
    ticket = _queue(root)
    with eph.lock(root):
        eph._put(root, dict(ticket, state=eph.CLAIMED, claimed_by=999_999_999,
                            claimed_at=time.time()))
    broken = eph.ledger_dir(root) / "eph-task-abcdef.json"
    broken.write_text("{")
    os.utime(broken, (1, 1))
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 1


def test_an_unreadable_ticket_is_on_the_list(quiet, capsys):  # noqa: F811
    root, *_ = quiet
    ticket = _queue(root)
    eph._ticket_path(root, ticket["id"]).write_text("{")
    _st(root, "--list")
    assert f"{ticket['id']}  UNKNOWN" in capsys.readouterr().out


def test_a_grant_with_no_ticket_and_no_record_is_reported_once(quiet, monkeypatch, capsys):  # noqa: F811
    import json
    import os
    root, _panes, launched, _ = quiet
    comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, actor=None: lambda item, body: comments.append((item, body)))
    grant = eph.ledger_dir(root) / "eph-task-abcdef" / "grant.json"
    grant.parent.mkdir(parents=True)
    grant.write_text(json.dumps({"item": "it-1"}))
    assert eph.lost_launches(root, time.time()) == []           # it may still be launching
    past = time.time() - eph.LAUNCH_GRACE_S - 60
    os.utime(grant, (past, past))
    ticket = _queue(root)
    assert eph.lost_launches(root, time.time()) == []           # its ticket went back
    with eph.lock(root):
        eph.settle(root, ticket["id"])
    for _ in range(2):
        assert _st(root, "--reap") == cli.OK
    from shantytown.events import FilesEvents
    incident, = FilesEvents(root / "events").pending("boss")
    assert incident.reason == "ephemeral-launch-lost" and "grant only" in incident.detail
    ((item, body),) = comments
    assert item == "it-1" and "UNKNOWN" in body and not launched and eph.tickets(root) == []
    capsys.readouterr()
    _st(root, "--list")
    assert "eph-task-abcdef  UNKNOWN" in capsys.readouterr().out


# --- a claim that comes back ------------------------------------------------------------

def _claim(root, **kw):
    with eph.lock(root):
        return eph.claim_next(root, cap=1, now=time.time(), item_state=lambda _: "open", **kw)[0]


def test_a_hand_back_from_another_host_is_kept_even_without_the_file(tmp_path):
    ticket = _queue(tmp_path)
    claim = _claim(tmp_path)
    with eph.lock(tmp_path):
        assert eph.give_back(tmp_path, claim)
        (back,) = eph.tickets(tmp_path)
        assert back["state"] == eph.QUEUED and back["enqueued_at"] == ticket["enqueued_at"]
    claim = _claim(tmp_path)
    with eph.lock(tmp_path):
        eph.settle(tmp_path, claim["id"])       # gone, and nothing says why
        assert eph.give_back(tmp_path, claim)
    (back,) = eph.tickets(tmp_path)
    assert back["state"] == eph.QUEUED and "claim_id" not in back


def test_a_late_hand_back_cannot_queue_the_work_twice(tmp_path):
    _queue(tmp_path)
    old = _claim(tmp_path)
    new = _claim(tmp_path, pid_alive=lambda _: False)
    with eph.lock(tmp_path):
        assert not eph.give_back(tmp_path, old)             # another claim has it
        assert eph.tickets(tmp_path) == [new]
        eph.write(tmp_path, {"name": "eph-task-abcdef", "state": eph.LIVE, "item": "it-1",
                             "ticket": new["id"], "ticket_claim": new["claim_id"],
                             "spawned_at": time.time()})
        eph.settle(tmp_path, new["id"])
        assert not eph.give_back(tmp_path, old)             # it launched
        assert not eph.give_back(tmp_path, new)
    assert eph.tickets(tmp_path) == []


def test_a_cancelled_ticket_is_not_brought_back(tmp_path):
    _queue(tmp_path)
    claim = _claim(tmp_path)
    with eph.lock(tmp_path):
        eph.cancel(tmp_path, claim["id"], "boss", time.time())
        assert not eph.give_back(tmp_path, claim)
    assert eph.tickets(tmp_path) == []


def test_a_ticket_cancelled_during_a_launch_that_dies_stays_cancelled(quiet, monkeypatch):  # noqa: F811
    root, _panes, launched, _ = quiet
    ticket = _queue(root)
    _stop_after_grant(monkeypatch, Killed())
    with pytest.raises(Killed):
        _st(root, "--drain")
    assert _st(root, "--stop", ticket["id"]) == cli.OK
    _st(root, "--drain")
    assert eph.tickets(root) == [] and not launched
    (rec,) = eph.records(root)
    assert rec["result"]["cause"] == "launcher died"


def test_an_earlier_job_of_a_returned_ticket_does_not_settle_its_new_claim(tmp_path):
    ticket = _queue(tmp_path)
    with eph.lock(tmp_path):
        eph.write(tmp_path, {"name": "eph-task-abcdef", "state": eph.DONE, "item": "it-1",
                             "ticket": ticket["id"], "ticket_claim": "0" * 32})
    first = _claim(tmp_path)
    again = _claim(tmp_path, pid_alive=lambda _: False)
    assert again["id"] == first["id"] and again["recoveries"] == 1


# --- the tooling source is silent ---------------------------------------------------------

def test_a_silent_tooling_source_requeues_with_a_wait_then_fails(quiet, monkeypatch):  # noqa: F811
    from shantytown.provision import ProvisionError, SourceUnavailable
    root, _panes, launched, _ = quiet
    refusal = SourceUnavailable("Quipu tooling source unavailable")

    def refuse(a, card, *_a, **_k):
        launched.append(card)
        return cli._launch_refused(a, refusal)
    monkeypatch.setattr(cli, "_launch", refuse)
    first = _queue(root)
    for n in range(1, cli._SOURCE_REQUEUES_MAX + 1):
        _st(root, "--drain")
        (back,) = eph.tickets(root)
        assert back["id"] == first["id"] and back["source_requeues"] == n
        assert back["not_before"] > time.time() and len(launched) == n
        _st(root, "--drain")
        assert len(launched) == n                   # it waits
        with eph.lock(root):
            eph.enqueue(root, dict(back, not_before=None))
    _st(root, "--drain")
    (rec,) = eph.records(root)
    assert eph.tickets(root) == [] and "source unavailable" in rec["result"]["summary"]

    refusal = ProvisionError("Quipu tooling source rejected or truncated the read")
    _queue(root, "it-2")
    _st(root, "--drain")
    assert eph.tickets(root) == []                  # an answer is not an outage


@pytest.mark.parametrize("error,outage", [("ToolingUnavailable", True), ("ToolingError", False)])
def test_provisioning_names_an_outage_apart_from_a_bad_answer(tmp_path, monkeypatch, error, outage):
    from shantytown import instructions, provision, tooling
    from shantytown.protocols import Agent
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / ".shanty").mkdir()
    monkeypatch.setattr(instructions, "prepare", lambda *a, **k: None)

    def load(*_a, **_k):
        raise getattr(tooling, error)("no")
    monkeypatch.setattr(tooling, "load", load)
    with pytest.raises(provision.ProvisionError) as caught:
        provision.provision(Agent(name="w", role="worker", workspace=str(workspace)),
                            tmp_path / ".shanty")
    assert isinstance(caught.value, provision.SourceUnavailable) is outage
