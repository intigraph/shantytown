"""A withdrawn-refusal notice belongs to the session whose cycle was refused.

An agent was relaunched an hour after its cycle was refused. The refusals were
still in the outbox, and the thirty-minute throttle released them one at a time,
so the new session was sent to look for background shells it never had.
"""
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shantytown import cycle, notify

LAUNCH = 1_700_000_000.0
SHELLS = '3 background shell(s) still running'


def stamp(root, agent='worker', at=LAUNCH):
    path = root / 'launched' / f'{agent}.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text('{}')
    os.utime(path, (at, at))


def refuse(requests, monkeypatch, at, checkpoint='saved', agent='worker',
           reason=SHELLS, paths=(), **options):
    with monkeypatch.context() as clock:
        clock.setattr(cycle.time, 'time', lambda: at)
        requests.request(agent, checkpoint, **options)
        requests.mark_refused(agent, reason, [SimpleNamespace(path=p) for p in paths])
        requests.withdraw_refused()


def deliver(root, requests, accepted=True):
    """One delivery by a fresh notifier, as each tend tick makes one."""
    push = Mock(side_effect=lambda reg, panes, agent, msg: agent if accepted else None)
    log = []
    told = notify.CycleBlockedNotifier(root, None, None, push=push).deliver_withdrawn(
        requests, log=log.append)
    return told, [call.args[-1] for call in push.call_args_list], log


def history(root):
    return (root / 'notify/cycle-refusals.jsonl').read_text().splitlines()


def test_refusal_older_than_the_launch_is_dropped_with_one_log_line(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH - 3600, auto=True)
    stamp(tmp_path)
    told, sent, log = deliver(tmp_path, requests)
    assert (told, sent) == ([], [])
    assert requests.refusal_notifications() == {}
    assert len(log) == 1 and 'worker' in log[0] and SHELLS in log[0]
    assert len(history(tmp_path)) == 1


def test_dropped_refusal_does_not_throttle_the_same_refusal_of_this_session(
        tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH - 3600, 'old')
    refuse(requests, monkeypatch, LAUNCH + 60, 'new')
    stamp(tmp_path)
    told, sent, log = deliver(tmp_path, requests)
    assert told == ['worker'] and len(sent) == 1 and len(log) == 1
    assert requests.refusal_notifications() == {}


@pytest.mark.parametrize('after', [0, 60])
def test_refusal_of_the_current_session_is_delivered_also_after_a_failed_push(
        tmp_path, monkeypatch, after):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH + after)
    stamp(tmp_path)
    told, sent, log = deliver(tmp_path, requests, accepted=False)
    assert told == [] and len(sent) == 1 and log == []
    assert len(requests.refusal_notifications()) == 1
    told, sent, _ = deliver(tmp_path, requests)
    assert told == ['worker'] and SHELLS in sent[0]
    assert requests.refusal_notifications() == {}


def test_unreadable_launch_time_delivers(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH - 3600)
    stamp(tmp_path, 'other')                # another agent's launch says nothing here
    told, sent, log = deliver(tmp_path, requests)
    assert told == ['worker'] and len(sent) == 1 and log == []


@pytest.mark.parametrize('at', [None, 'yesterday', True])
def test_refusal_that_cannot_be_dated_is_delivered(tmp_path, monkeypatch, at):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH - 3600)
    outbox = tmp_path / 'notify/cycle-refusal-outbox.json'
    events = json.loads(outbox.read_text())
    for event in events.values():
        event['request']['refused']['at'] = at
    outbox.write_text(json.dumps(events))
    stamp(tmp_path)
    told, sent, _ = deliver(tmp_path, requests)
    assert told == ['worker'] and len(sent) == 1


def test_three_equal_refusals_give_one_message_the_newest(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    # Only the newest is automatic, so its text shows which one was sent.
    for n in (3, 1, 2):
        refuse(requests, monkeypatch, LAUNCH + n, f'checkpoint {n}', auto=n == 3)
    told, sent, _ = deliver(tmp_path, requests, accepted=False)
    assert told == [] and len(sent) == 1
    assert len(requests.refusal_notifications()) == 3   # not accepted: all kept
    told, sent, _ = deliver(tmp_path, requests)
    assert told == ['worker'] and len(sent) == 1
    assert 'st wanted to restart' in sent[0]
    assert requests.refusal_notifications() == {}
    assert len(history(tmp_path)) == 3


def test_only_equal_refusals_of_one_agent_are_merged(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH + 1)
    refuse(requests, monkeypatch, LAUNCH + 2, reason='work would be lost', paths=['/a'])
    refuse(requests, monkeypatch, LAUNCH + 3, reason='work would be lost', paths=['/b'])
    refuse(requests, monkeypatch, LAUNCH + 4, agent='other')
    told, sent, _ = deliver(tmp_path, requests)
    assert sorted(told) == ['other', 'worker', 'worker', 'worker']
    assert len(set(sent)) == 4


def test_refusal_filed_during_delivery_is_not_acknowledged_unread(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH + 1, 'first')

    def push(reg, panes, agent, msg):
        refuse(requests, monkeypatch, LAUNCH + 2, 'second')
        return agent
    notify.CycleBlockedNotifier(tmp_path, None, None, push=push).deliver_withdrawn(requests)
    left = requests.refusal_notifications().values()
    assert [event['request']['checkpoint'] for event in left] == ['second']


@pytest.mark.parametrize('options, why', [
    (dict(settings_stale=True, no_in_place=True), 'older settings'),
    (dict(runtime_update=dict(running='1.0', installed='1.1')), '1.0 to 1.1'),
    (dict(), 'context'),
])
def test_automatic_restart_is_not_called_the_agents_request(
        tmp_path, monkeypatch, options, why):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH, paths=['/work/dirty'], auto=True, **options)
    (message,) = deliver(tmp_path, requests)[1]
    assert 'st wanted to restart' in message and why in message
    assert SHELLS in message and '/work/dirty' in message
    assert 'need not submit a new request' in message
    assert 'your requested' not in message and '--self' not in message


def test_own_request_still_asks_for_a_new_one(tmp_path, monkeypatch):
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH)
    (message,) = deliver(tmp_path, requests)[1]
    assert message.startswith('your requested context cycle was REFUSED')
    assert 'submit a NEW request' in message and 'st wanted' not in message


def test_automatic_restart_without_a_handoff_keeps_the_recipe(tmp_path, monkeypatch):
    """Only the agent can write the missing handoff, so this one still asks."""
    requests = cycle.Requests(tmp_path)
    gate = cycle.DurableGate('worker', 'task-1', '2026-01-01T00:00:00Z', False)
    refuse(requests, monkeypatch, LAUNCH, reason=gate.render(), auto=True,
           checkpoint_bead='task-1', settings_stale=True)
    (message,) = deliver(tmp_path, requests)[1]
    assert message.startswith('Cycle REFUSED and withdrawn.')
    assert 'st wanted to restart' in message and 'older settings' in message
    assert '--checkpoint-bead task-1' in message


def test_tend_drops_the_notice_of_the_session_before_the_launch(
        tmp_path, monkeypatch, capsys):
    from shantytown import cli
    from tests.test_cycle_refusal_backoff import _tend_world
    from tests.test_tend import _Args
    _tend_world(tmp_path, monkeypatch)
    requests = cycle.Requests(tmp_path)
    refuse(requests, monkeypatch, LAUNCH - 3600, auto=True)
    stamp(tmp_path)
    push = Mock(return_value='worker')
    real = notify.CycleBlockedNotifier
    monkeypatch.setattr(notify, 'CycleBlockedNotifier', lambda *a: real(*a, push=push))
    cli._tend_once(_Args(tmp_path, backend='files'))
    push.assert_not_called()
    assert requests.refusal_notifications() == {}
    assert capsys.readouterr().err.count(SHELLS) == 1
