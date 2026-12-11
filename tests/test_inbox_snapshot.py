"""Wire-count regression tests for list snapshots and stop/haul observations."""
import json
from types import SimpleNamespace

import pytest

from shantytown import inbox_snapshot as snapshot
from shantytown import stop_event
from shantytown.sd import SdTracker
from test_message_graph_inbox import FakeMsgTracker, FakeLegacy
from shantytown.inbox import MessageGraphInbox


@pytest.fixture
def wire(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path))
    state = SimpleNamespace(tx=1, store='test-store', calls=[], failure=None)

    class Reply:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, size):
            return json.dumps({'store_id': state.store, 'watermark_tx': state.tx}).encode()

    def open_wire(request, **kwargs):
        state.calls.append(request.full_url)
        if state.failure:
            raise state.failure
        return Reply()
    monkeypatch.setattr(snapshot, 'urlopen', open_wire)
    # The request still traverses production budget/identity admission.
    return state


def box_for(wire, count=1, *, graph='https://example.test/board', recipient='worker'):
    class Tracker(FakeMsgTracker):
        timeout = 2
        inbox_snapshot = SdTracker.inbox_snapshot
        def prove_store(self):
            return SimpleNamespace(quipu_url='http://example.test', graph=graph)
        def list_messages(self, *args, **kwargs):
            wire.calls.append('list')
            return super().list_messages(*args, **kwargs)
    tracker = Tracker()
    tracker.msgs = [dict(id=f'msg-{i}', to=recipient, text=f'message {i}',
                         read_at=None, **{'from': None}) for i in range(count)]
    return MessageGraphInbox(FakeLegacy([]), tracker, legacy_read=False), tracker


@pytest.mark.parametrize('count', [1, 200])
def test_unchanged_list_is_one_wire_call_across_instances(wire, count):
    box, _ = box_for(wire, count)
    assert len(box.unread('worker')) == count
    assert wire.calls == ['http://example.test/watermark', 'list',
                          'http://example.test/watermark']
    wire.calls.clear()
    other, tracker = box_for(wire, count)
    assert other.unread_view('worker', limit=20)[0] == count
    assert wire.calls == ['http://example.test/watermark']
    assert not tracker.list_calls


def test_changed_revision_and_store_and_recipient_cannot_reuse(wire):
    box, _ = box_for(wire)
    box.unread('worker')
    for change in ('revision', 'store', 'recipient', 'graph'):
        wire.calls.clear()
        if change == 'revision':
            wire.tx += 1
        elif change == 'store':
            wire.store = 'replacement'
        box, _ = box_for(wire, graph='https://example.test/other' if change == 'graph'
                         else 'https://example.test/board')
        box.unread('other' if change == 'recipient' else 'worker')
        assert wire.calls.count('list') == 1


@pytest.mark.parametrize('failure', [snapshot.cache.ReadBudgetRefused('refused'),
    snapshot.HTTPError('http://example.test/watermark', 403, 'refused', {}, None),
    snapshot.HTTPError('http://example.test/watermark', 429, 'quota', {}, None)])
def test_watermark_refusal_never_enumerates_or_serves_cached_rows(wire, failure):
    box, tracker = box_for(wire)
    box.unread('worker')
    wire.calls.clear()
    wire.failure = failure
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.unread('worker')
    assert wire.calls == ['http://example.test/watermark']
    assert len(tracker.list_calls) == 1


def test_moving_snapshot_is_unknown_and_not_published(wire):
    box, tracker = box_for(wire)
    original = tracker.list_messages
    def moving(*args, **kwargs):
        wire.tx += 1
        return original(*args, **kwargs)
    tracker.list_messages = moving
    with pytest.raises(RuntimeError, match='watermark moved'):
        box.unread('worker')
    tracker.list_messages = original
    wire.calls.clear()
    assert len(box.unread('worker')) == 1
    assert 'list' in wire.calls


@pytest.mark.parametrize('mode', ['drain', 'haul'])
def test_one_observation_per_stop_even_with_two_consumers(wire, monkeypatch, mode):
    box, tracker = box_for(wire)
    box.unread('worker')
    wire.calls.clear()
    def consume(args):
        first, _ = box_for(wire)
        second, _ = box_for(wire)
        assert first.unread('worker') == second.unread('worker')
        return 0
    monkeypatch.setattr(stop_event, '_main', consume)
    assert stop_event.main([mode]) == 0
    assert wire.calls == ['http://example.test/watermark']
    # Sixty stops/hour with two consumers: 120 observations become 60.
    wire.calls.clear()
    for _ in range(60):
        assert stop_event.main([mode]) == 0
    assert len(wire.calls) == 60


def test_send_and_ack_keep_their_original_sdk_calls(wire):
    box, tracker = box_for(wire, count=0)
    sent = box.deliver_once('worker', 'hello', key='one')
    assert len(tracker.sent) == 1 and wire.calls == []
    box.mark_read('worker', [sent.id])
    assert tracker.show_calls == [sent.id]
    assert tracker.read_calls == [[sent.id]] and wire.calls == []


def test_failed_observation_is_shared_without_retry(wire):
    wire.failure = snapshot.cache.ReadBudgetRefused('refused')
    with snapshot.observation():
        for _ in range(2):
            box, _ = box_for(wire)
            with pytest.raises(RuntimeError, match='UNKNOWN'):
                box.unread('worker')
    assert wire.calls == ['http://example.test/watermark']


def test_failed_refresh_never_falls_back_to_older_snapshot(wire):
    box, tracker = box_for(wire)
    box.unread('worker')
    wire.tx += 1
    wire.calls.clear()
    def refused(*args, **kwargs):
        wire.calls.append('refused-list')
        raise RuntimeError('listing refused')
    tracker.list_messages = refused
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.unread('worker')
    assert wire.calls == ['http://example.test/watermark', 'refused-list']


def test_clock_expiry_refreshes_even_without_writes(wire, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(snapshot.cache.time, 'time', lambda: now[0])
    box, tracker = box_for(wire)
    box.unread('worker')
    now[0] += 61
    tracker.msgs.clear()
    wire.calls.clear()
    assert box.unread('worker') == []
    assert wire.calls.count('list') == 1


@pytest.mark.parametrize('oldest_first', [False, True])
def test_legacy_pages_remain_bounded_across_cached_and_changed_windows(wire, oldest_first):
    from shantytown.inbox import Message

    box, tracker = box_for(wire, count=2)
    calls = []
    class Legacy:
        def unread(self, me):
            pytest.fail('legacy metadata must stay bounded')
        def unread_view(self, me, *, limit, oldest_first):
            calls.append((me, limit, oldest_first))
            return 1700, [Message(f'seed-{i}', me, 'legacy') for i in range(limit)]
    box = MessageGraphInbox(Legacy(), tracker)
    for changed in (False, False, True):
        if changed:
            wire.tx += 1
        total, page = box.unread_view('worker', limit=3, oldest_first=oldest_first)
        assert total == 1702
        assert [m.id for m in page] == (['seed-0', 'seed-1', 'seed-2'] if oldest_first
                                      else ['msg-1', 'msg-0', 'seed-0'])
    assert calls == [('worker', 3, oldest_first)] * 3
    assert len(tracker.list_calls) == 2


def test_legacy_counts_stay_bounded_across_cached_and_changed_windows(wire):
    box, tracker = box_for(wire, count=2)
    calls = []
    class Legacy:
        def unread(self, me):
            pytest.fail('legacy metadata must stay bounded')
        def unread_count(self, me):
            calls.append(me)
            return 1700
    box = MessageGraphInbox(Legacy(), tracker)
    for changed in (False, False, True):
        if changed:
            wire.tx += 1
        assert box.unread_count('worker') == 1702
    assert calls == ['worker'] * 3
    assert len(tracker.list_calls) == 2


def test_unreadable_watermark_uses_full_read_without_cached_empty(wire):
    box, tracker = box_for(wire, count=0)
    assert box.unread('worker') == []
    tracker.msgs = [dict(id='new', to='worker', text='new mail', read_at=None,
                         **{'from': None})]
    wire.calls.clear()
    wire.failure = TimeoutError('unreadable watermark')
    assert [m.id for m in box.unread('worker')] == ['new']
    assert wire.calls == ['http://example.test/watermark', 'list']
    def unknown(*args, **kwargs):
        raise RuntimeError('store UNKNOWN')
    tracker.list_messages = unknown
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.unread('worker')


def test_fake_store_reads_per_stop(wire):
    calls = []
    def full_read():
        calls.extend(['/health', '/stats', '/query'])
        return {'legacy': [], 'window': []}
    def stop():
        with snapshot.observation():
            return snapshot.read('http://example.test', 'board', 'worker', False,
                                 2, full_read)
    stop()
    assert calls == ['/health', '/stats', '/query']
    calls.clear()
    stop()
    assert calls == []
    wire.tx += 1
    stop()
    assert calls == ['/health', '/stats', '/query']

def test_changed_watermark_refreshes_once_for_two_stop_consumers(wire, monkeypatch):
    box, _ = box_for(wire)
    box.unread('worker')
    wire.tx += 1
    wire.calls.clear()
    def consume(args):
        for _ in range(2):
            current, _ = box_for(wire)
            assert len(current.unread('worker')) == 1
        return 0
    monkeypatch.setattr(stop_event, '_main', consume)
    assert stop_event.main(['haul']) == 0
    assert wire.calls == ['http://example.test/watermark', 'list',
                          'http://example.test/watermark']
