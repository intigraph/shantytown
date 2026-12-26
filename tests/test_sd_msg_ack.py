"""Acknowledging a listed native message costs one `sd msg ack`, not show plus read."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import inbox_snapshot
from shantytown.inbox import MarkReadIncomplete, Message, MessageGraphInbox
from shantytown.sd import SdTracker
from test_inbox_snapshot import wire  # noqa: F401 -- fixture
from test_message_graph_inbox import FakeLegacy

WINDOW = 'https://example.test/board/messages/2026-W52'


UNKNOWN_ACK = "error: unrecognized subcommand 'ack'"


def ok(value):
    return SimpleNamespace(returncode=0, stdout=json.dumps(value), stderr='')


def failed(reason, code=1):
    return SimpleNamespace(returncode=code, stdout='', stderr=reason)


class Sd:
    """Counts every sd process and applies the store's own ack guards."""

    def __init__(self, count=1):
        self.calls = []
        self.rows = {f'msg-{i}': dict(id=f'msg-{i}', to='reader', text=f'body {i}', read_at=None,
                                      **{'from': 'sender'}) for i in range(count)}
        self.ack = None  # replaces the ack answer

    def __call__(self, *args):
        self.calls.append(args)
        verb = args[1]
        if args == ('msg', 'inbox', '--help'):
            return ok({})
        if verb == 'inbox':
            to = args[args.index('--to') + 1]
            page = [dict(r, window=WINDOW) for r in self.rows.values()
                    if r['to'] == to and r['read_at'] is None]
            return ok(dict(messages=page, total=len(page), returned=len(page), has_more=False,
                           to=to, since='2026-12-18T00:00:00Z', windows=[WINDOW]))
        if verb == 'ack':
            assert args == ('msg', 'ack', args[2], '--to', args[4], '--window', WINDOW, '--json')
            if self.ack is not None:
                return self.ack(args[2])
            row = self.rows.get(args[2])
            marked = bool(row and row['to'] == args[4] and row['read_at'] is None)
            if marked:
                row['read_at'] = 'now'
            return ok(dict(id=args[2], marked=marked))
        if verb == 'show':
            row = self.rows.get(args[2])
            return ok(row) if row else failed(f'no message {args[2]}')
        if verb == 'read':
            ids = args[2:args.index('--all-windows')]
            for i in ids:
                self.rows[i]['read_at'] = 'now'
            return ok([dict(id=i, marked=True) for i in ids])
        pytest.fail(f'unexpected sd call {args}')

    def verbs(self):
        return [call[1] for call in self.calls]


def box_for(sd, legacy=None):
    trk = object.__new__(SdTracker)
    trk._bd = sd
    trk.prove_store = lambda: SimpleNamespace(quipu_url=None)
    return MessageGraphInbox(FakeLegacy(legacy or []), trk, legacy_read=legacy is not None)


def listed(sd, legacy=None):
    box = box_for(sd, legacy)
    box.unread_view('reader')
    sd.calls.clear()
    return box


@pytest.mark.parametrize('me', ['reader', 'rig/reader'])
def test_normal_ack_of_a_listed_message_is_one_sd_call(me):
    sd = Sd()
    box = listed(sd)
    assert box.mark_read(me, ['msg-0']) == [
        Message('msg-0', 'reader', 'body 0', frm='sender', read=True)]
    assert sd.calls == [('msg', 'ack', 'msg-0', '--to', 'reader', '--window', WINDOW, '--json')]


def test_already_read_message_is_quiet_after_one_exact_show():
    sd = Sd()
    box = listed(sd)
    sd.rows['msg-0']['read_at'] = 'earlier'
    assert box.mark_read('reader', ['msg-0']) == []
    assert sd.verbs() == ['ack', 'show']
    assert sd.rows['msg-0']['read_at'] == 'earlier'


@pytest.mark.parametrize('case', ['foreign', 'absent'])
def test_foreign_or_absent_message_is_refused_after_one_exact_show(case):
    sd = Sd()
    box = listed(sd)
    if case == 'foreign':
        sd.rows['msg-0']['to'] = 'other'
    else:
        del sd.rows['msg-0']
    with pytest.raises(RuntimeError, match='refused inbox acknowledgment of msg-0'):
        box.mark_read('reader', ['msg-0'])
    assert sd.verbs() == ['ack', 'show']


def test_a_row_listed_for_one_recipient_cannot_be_acked_by_another():
    sd = Sd()
    box = listed(sd)
    with pytest.raises(RuntimeError, match='no such message to this recipient'):
        box.mark_read('other', ['msg-0'])
    assert sd.verbs() == ['ack', 'show'] and sd.rows['msg-0']['read_at'] is None


def test_not_marked_yet_still_unread_is_unknown():
    sd = Sd()
    box = listed(sd)
    sd.ack = lambda i: ok(dict(id=i, marked=False))
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.mark_read('reader', ['msg-0'])
    assert sd.verbs() == ['ack', 'show']


def lost(_):
    raise subprocess.TimeoutExpired('sd', 30)


@pytest.mark.parametrize('answer', [
    lambda i: failed(f'HTTP 503: "{UNKNOWN_ACK}"'),
    lambda i: failed(UNKNOWN_ACK),
    lambda i: failed(f'HTTP 503: "{UNKNOWN_ACK}"', 2),
    lambda i: failed(f"upstream error\n{UNKNOWN_ACK}", 2),
    lambda i: failed(f"{UNKNOWN_ACK} in upstream response", 2),
    lambda i: failed("error: unrecognized subcommand 'read'", 2),
    lambda i: SimpleNamespace(returncode=2, stderr='', stdout=json.dumps(
        {'error': {'message': UNKNOWN_ACK}})),
    lost, lambda i: failed('quipu /update answered HTTP 503'),
    lambda i: failed("unexpected argument '--window'", 2),
    lambda i: SimpleNamespace(returncode=0, stdout='', stderr=''),
    lambda i: ok([]), lambda i: ok(dict(id=i)), lambda i: ok(dict(id=i, marked='true')),
    lambda i: ok(dict(id='msg-9', marked=True))])
@pytest.mark.parametrize('direct', [False, True])
def test_lost_or_malformed_reply_is_unknown_without_a_wider_read(answer, direct):
    sd = Sd()
    box = listed(sd)
    sd.ack = answer

    def acknowledge():
        if direct:
            return box._tracker.ack_message('msg-0', to='reader', window=WINDOW)
        return box.mark_read('reader', ['msg-0'])

    with pytest.raises(RuntimeError, match='UNKNOWN'):
        acknowledge()
    assert sd.verbs() == ['ack']
    assert sd.rows['msg-0']['read_at'] is None
    sd.ack = None
    assert acknowledge()
    assert sd.verbs() == ['ack', 'ack']


def test_error_in_a_batch_stops_and_keeps_every_body():
    sd = Sd(3)
    box = listed(sd)
    sd.ack = lambda i: ok(dict(id=i, marked=True)) if i == 'msg-0' else lost(i)
    with pytest.raises(MarkReadIncomplete) as caught:
        box.mark_read('reader', ['msg-0', 'msg-1', 'msg-2'])
    assert sd.verbs() == ['ack', 'ack']
    assert [m.id for m in caught.value.marked] == ['msg-0']
    assert [(m.id, m.body) for m, _ in caught.value.failed] == [
        ('msg-1', 'body 1'), ('msg-2', 'body 2')]
    assert 'UNKNOWN' in caught.value.failed[0][1]
    assert 'not attempted' in caught.value.failed[1][1]


def test_id_without_a_window_keeps_show_and_read():
    sd = Sd()
    assert [m.id for m in box_for(sd).mark_read('reader', ['msg-0'])] == ['msg-0']
    assert sd.verbs() == ['show', 'read']


def test_unlisted_refusal_leaves_the_whole_selection_unmarked():
    sd = Sd(1)
    seed = Message('sd-1', 'reader', 'seed')
    box = listed(sd, [seed])
    sd.rows['msg-7'] = dict(sd.rows['msg-0'], id='msg-7', to='other')
    with pytest.raises(RuntimeError, match='no such message to this recipient'):
        box.mark_read('reader', ['sd-1', 'msg-0', 'msg-7'])
    assert sd.verbs() == ['show'] and box._legacy.marked == []


@pytest.mark.parametrize('diagnostic', [
    UNKNOWN_ACK,
    UNKNOWN_ACK + "\n\nUsage: sd msg <COMMAND>\n\nFor more information, try '--help'.\n",
])
def test_sd_without_ack_keeps_show_and_read_and_is_asked_once(diagnostic):
    sd = Sd(3)
    box = listed(sd)
    sd.ack = lambda i: failed(diagnostic, 2)
    assert [m.id for m in box.mark_read('reader', ['msg-0', 'msg-1'])] == ['msg-0', 'msg-1']
    assert sd.verbs() == ['ack', 'show', 'show', 'read']
    sd.calls.clear()
    assert [m.id for m in box.mark_read('reader', ['msg-2'])] == ['msg-2']
    assert sd.verbs() == ['show', 'read']


def test_window_survives_the_shared_snapshot(wire):  # noqa: F811
    """A second process lists from the cache, with no sd call, and still acks in one."""
    sd = Sd()
    for _ in range(2):
        sd.calls.clear()
        box = box_for(sd)
        box._tracker.timeout = 2
        box._tracker.prove_store = lambda: SimpleNamespace(
            quipu_url='http://example.test', graph='https://example.test/board')
        assert box.unread_count('reader') == 1
    assert box.mark_read('reader', ['msg-0'])[0].read
    assert sd.verbs() == ['ack']


@pytest.mark.parametrize('window', [3, ['w']])
def test_snapshot_refuses_a_malformed_window(window):
    row = dict(id='msg-0', to='reader', body='b', frm=None, read=False, window=window)
    with pytest.raises(ValueError, match='invalid inbox message'):
        inbox_snapshot._validate({'legacy': [], 'window': [row]})
