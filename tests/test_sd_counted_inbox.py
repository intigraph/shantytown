"""Counted native pages never imply exhaustive message coverage."""
import json
from types import SimpleNamespace

import pytest

from shantytown.sd import SdTracker
from shantytown.inbox import MessageGraphInbox
from test_message_graph_inbox import FakeLegacy
from test_inbox_snapshot import wire


def ok(value):
    return SimpleNamespace(returncode=0, stdout=json.dumps(value), stderr='')


def page(total=1):
    return dict(messages=[dict(id='msg-1', to='reader', text='hello', read_at=None,
                               window='window')], total=total, returned=1,
                has_more=total > 1, to='reader', since='2026-12-01T00:00:00Z',
                windows=['window'])


def tracker(answers):
    trk = object.__new__(SdTracker)
    calls = []
    def call(*args):
        calls.append(args)
        return answers.pop(0)
    trk._bd = call
    return trk, calls


def test_feature_probe_is_cached_but_pages_are_fresh():
    trk, calls = tracker([ok({}), ok(page()), ok(page())])
    assert trk.message_inbox('reader')['total'] == 1
    trk.message_inbox('reader')
    assert calls == [('msg', 'inbox', '--help'),
                     ('msg', 'inbox', '--to', 'reader', '--limit', '50', '--json')] * 1 + [
                     ('msg', 'inbox', '--to', 'reader', '--limit', '50', '--json')]


@pytest.mark.parametrize('reason', ["error: unrecognized subcommand 'inbox'",
                                    'quipu /query answered HTTP 408'])
def test_only_unsupported_or_query_timeout_allows_compatibility(reason):
    failed = SimpleNamespace(returncode=1, stdout='', stderr=reason)
    answers = [failed] if 'subcommand' in reason else [ok({}), failed]
    trk, _ = tracker(answers)
    assert trk.message_inbox('reader') is None


@pytest.mark.parametrize('change', [dict(total=True), dict(has_more=True),
    dict(returned=0), dict(to='other'), dict(messages=[]), dict(total=2)])
def test_inconsistent_counted_answers_are_unknown(change):
    value = page()
    value.update(change)
    trk, _ = tracker([ok({}), ok(value)])
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        trk.message_inbox('reader')


def test_other_failures_do_not_fall_back():
    trk, calls = tracker([ok({}), SimpleNamespace(returncode=1, stdout='', stderr='HTTP 403')])
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        trk.message_inbox('reader')
    assert len(calls) == 2


def test_count_and_oldest_page_preserve_native_total_and_legacy():
    value = page(100)
    trk = SimpleNamespace(message_inbox=lambda _: value)
    box = MessageGraphInbox(FakeLegacy([]), trk)
    assert box.unread_count('reader') == 100
    total, rows = box.unread_view('reader', limit=1, oldest_first=True)
    assert total == 100 and [m.id for m in rows] == ['msg-1']


def test_exhaustive_read_falls_back_when_native_page_has_more():
    from shantytown.answer import Answer
    trk = SimpleNamespace(message_inbox=lambda _: page(100), list_messages=lambda *a, **k:
                          Answer.complete_read([], how='compatibility fixture'))
    box = MessageGraphInbox(FakeLegacy([]), trk)
    assert box.unread('reader') == []


def native_box(wire):
    class Tracker:
        timeout = 2
        counted_inbox_snapshot = SdTracker.counted_inbox_snapshot
        inbox_snapshot = SdTracker.inbox_snapshot
        def prove_store(self):
            return SimpleNamespace(quipu_url='http://example.test', graph='https://example.test/board')
        def message_inbox(self, recipient):
            wire.calls.append('native')
            return page(100)
        def list_messages(self, *args, **kwargs):
            from shantytown.answer import Answer
            wire.calls.append('list')
            return Answer.complete_read([], how='exhaustive fixture')
    return MessageGraphInbox(FakeLegacy([]), Tracker(), legacy_read=False)


def test_counted_snapshot_is_measured_and_cannot_satisfy_exhaustive_read(wire):
    box = native_box(wire)
    assert box.unread_count('reader') == 100
    assert wire.calls == ['http://example.test/watermark', 'native',
                          'http://example.test/watermark']
    wire.calls.clear()
    assert box.unread_count('reader') == 100
    assert wire.calls == ['http://example.test/watermark']
    wire.calls.clear()
    assert box.unread('reader') == []
    assert wire.calls == ['http://example.test/watermark', 'native', 'list',
                          'http://example.test/watermark']


def test_counted_snapshot_watermark_failure_reads_full_native(wire):
    box = native_box(wire)
    assert box.unread_count('reader') == 100
    wire.calls.clear()
    wire.failure = TimeoutError('unavailable')
    assert box.unread_count('reader') == 100
    assert wire.calls == ['http://example.test/watermark', 'native']
    def unavailable(*args, **kwargs):
        raise RuntimeError('native inbox UNKNOWN')
    box._tracker.message_inbox = unavailable
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.unread_count('reader')


def test_counted_snapshot_replaces_raced_page_once(wire):
    box = native_box(wire)
    calls = []

    def raced(recipient):
        calls.append(recipient)
        if len(calls) == 1:
            wire.tx += 1
            return page(100)
        return page(1)

    box._tracker.message_inbox = raced
    assert box.unread_count('reader') == 1
    assert box.unread_count('reader') == 1
    assert calls == ['reader', 'reader']


def test_counted_snapshot_store_change_is_not_retried(wire):
    box = native_box(wire)
    original = box._tracker.message_inbox

    def moved(recipient):
        wire.store = 'different-store'
        wire.tx += 1
        return original(recipient)

    box._tracker.message_inbox = moved
    with pytest.raises(RuntimeError, match='watermark moved'):
        box.unread_count('reader')
    assert wire.calls.count('native') == 1


def test_counted_snapshot_movement_stays_unknown(wire):
    box = native_box(wire)
    original = box._tracker.message_inbox
    def moving(recipient):
        wire.tx += 1
        return original(recipient)
    box._tracker.message_inbox = moving
    with pytest.raises(RuntimeError, match='watermark moved'):
        box.unread_count('reader')
    assert wire.calls.count('native') == 2


# --- aegis-n1lu: counts never fall back to the unbounded message listing ------

@pytest.mark.parametrize('reader', ['count', 'view'])
def test_count_without_native_inbox_is_unknown_never_the_unbounded_list(reader):
    """The operator's Mac (sd 0.30.2, no `sd msg inbox`) fell back to `sd msg list
    --all-windows` on every status refresh; it outgrew quipu's 10 s query
    timeout (HTTP 408 every ~75 s, QuipuRepeatedTimeouts)."""
    listed = []
    trk = SimpleNamespace(message_inbox=lambda _: None,          # missing, or 408
                          list_messages=lambda *a, **k: listed.append(k) or pytest.fail('unbounded list'))
    box = MessageGraphInbox(FakeLegacy([]), trk)
    with pytest.raises(RuntimeError, match='unread count UNKNOWN'):
        box.unread_count('reader') if reader == 'count' else box.unread_view('reader', limit=100)
    assert listed == []


def test_old_sd_answers_408_as_none_and_the_count_is_unknown():
    trk, _ = tracker([ok({}), SimpleNamespace(returncode=1, stdout='', stderr='HTTP 408 query timeout')])
    assert trk.message_inbox('reader') is None                   # the native timeout, as before
    box = MessageGraphInbox(FakeLegacy([]), SimpleNamespace(message_inbox=lambda _: None,
                            list_messages=lambda *a, **k: pytest.fail('unbounded list')))
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.unread_count('reader')


def test_cli_count_prints_nothing_and_exits_cannot_tell(monkeypatch, capsys, tmp_path):
    from shantytown import cli, inbox_count_cache
    box = MessageGraphInbox(FakeLegacy([]), SimpleNamespace(
        message_inbox=lambda _: None, list_messages=lambda *a, **k: pytest.fail('unbounded list')))
    monkeypatch.setattr(cli, '_inbox', lambda a, default=None: box)
    monkeypatch.setattr(inbox_count_cache, 'get', lambda me: None)
    a = SimpleNamespace(count=True, read_id=[], read=False)
    assert cli._inbox_read(a, 'reader') == cli.CANNOT_TELL
    out = capsys.readouterr()
    assert out.out == '' and 'UNKNOWN' in out.err


def test_exhaustive_unread_still_uses_the_compatibility_list():
    """Only counted reads change; an explicit full read keeps its listing."""
    from shantytown.answer import Answer
    trk = SimpleNamespace(message_inbox=lambda _: None, list_messages=lambda *a, **k:
                          Answer.complete_read([], how='compatibility fixture'))
    assert MessageGraphInbox(FakeLegacy([]), trk).unread('reader') == []


# A busy quipu (a shed read) never widens to the compatibility
# enumeration, even when the message says HTTP 408 (a background sd reports
# a shed 408 with Retry-After as busy). A plain 408 keeps today's fallback.
BUSY_408 = ('quipu read not started (busy): quipu /query is busy (HTTP 408); '
            'retry after 2s (after 1 retries): request deadline exceeded')


@pytest.mark.parametrize('failed', [
    # sd with the BUSY kind: exit 9, JSON code BUSY.
    SimpleNamespace(returncode=9, stderr='', stdout=json.dumps(
        {'error': {'code': 'BUSY', 'message': BUSY_408,
                   'details': {'code': 'read_not_started', 'http_status': 408}}})),
    # Exit 9 alone, without a parseable envelope.
    SimpleNamespace(returncode=9, stdout='', stderr=BUSY_408),
    # The JSON code alone.
    SimpleNamespace(returncode=1, stderr='', stdout=json.dumps(
        {'error': {'code': 'BUSY', 'message': 'HTTP 408'}})),
    # TRANSITIONAL: sd 0.39 .. 0.42.0 exits 1 with the busy wording.
    SimpleNamespace(returncode=1, stdout='', stderr=BUSY_408),
    SimpleNamespace(returncode=1, stdout='', stderr='quipu query timed out: quipu /query '
                    'is busy (HTTP 408); retry after 2s (after 1 retries): {}'),
])
def test_a_busy_read_never_widens_to_the_compatibility_enumeration(failed):
    trk, calls = tracker([ok({}), failed])
    with pytest.raises(RuntimeError, match='busy.*not widening'):
        trk.message_inbox('reader')
    assert len(calls) == 2, 'the probe and the one inbox read; nothing wider'


def test_a_plain_408_still_permits_the_compatibility_enumeration():
    for stderr in ('quipu /query answered HTTP 408: query timeout',
                   'quipu query timed out: quipu /query answered HTTP 408: {}'):
        trk, _ = tracker([ok({}), SimpleNamespace(returncode=1, stdout='', stderr=stderr)])
        assert trk.message_inbox('reader') is None, stderr


def test_a_busy_inbox_read_stops_the_unread_view_before_any_wider_read():
    """End to end through MessageGraphInbox: busy raises, and the unbounded
    `sd msg list` window read is never called."""
    wider = []
    trk, calls = tracker([ok({}), SimpleNamespace(returncode=9, stdout='', stderr=BUSY_408)])
    trk.inbox_snapshot = None          # no snapshot reader: exercise fetch() itself
    box = object.__new__(MessageGraphInbox)
    box._tracker = trk
    box._legacy_read = False
    box._window_unread = lambda me: wider.append(me) or []
    with pytest.raises(RuntimeError, match='not widening'):
        box._unread_parts('aegis/crew/reader')
    assert wider == [] and len(calls) == 2


@pytest.mark.parametrize('stderr', [
    'quipu /query answered HTTP 408: query timeout',
    'quipu query timed out: quipu /query answered HTTP 408: {}',
    'HTTP 408 query timeout',
    'the store is busy but this is not an sd busy answer',
])
def test_the_transitional_busy_match_never_takes_a_plain_timeout(stderr):
    from shantytown.sd import _sd_busy
    assert not _sd_busy(SimpleNamespace(returncode=1, stdout='', stderr=stderr))


def test_a_busy_read_leaves_the_status_bar_count_unknown_not_zero(tmp_path, monkeypatch, capsys):
    """`st inbox --count` on a busy quipu: exit CANNOT_TELL, nothing on stdout
    (a parser must not read 0), and nothing cached."""
    import argparse
    from shantytown import cli, inbox_count_cache
    monkeypatch.setenv('ST_INBOX_COUNT_TTL', '180')
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    trk, calls = tracker([ok({}), SimpleNamespace(returncode=9, stdout='', stderr=BUSY_408)])
    trk.inbox_snapshot = trk.counted_inbox_snapshot = None
    box = object.__new__(MessageGraphInbox)
    box._tracker = trk
    box._legacy_read = False
    box._window_unread = lambda me: pytest.fail('busy must not widen')
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    args = argparse.Namespace(count=True, read=False, read_id=[], dry_run=False)
    assert cli._inbox_read(args, 'reader') == cli.CANNOT_TELL
    out = capsys.readouterr()
    assert out.out == '' and 'busy' in out.err
    assert inbox_count_cache.get('reader') is None
    assert len(calls) == 2


# --- st inbox reads only the bounded `sd msg inbox` page --------------------

def backlog_page(total, limit=50):
    rows = [dict(id=f'msg-{i}', to='lead', text=f'm{i}', read_at=None, window='window')
            for i in range(min(total, limit))]
    return dict(messages=rows, total=total, returned=len(rows), has_more=total > len(rows),
                to='lead', since='2026-12-01T00:00:00Z', windows=['window'])


@pytest.mark.parametrize('oldest_first', [False, True])
def test_plain_view_of_a_large_backlog_never_lists_the_whole_mailbox(oldest_first):
    """A lead with 944 unread messages: the plain `st inbox` listing used to
    widen the has_more page to `sd msg list --all-windows`, one read per
    backlog row. The view is the counted page and its total, nothing more."""
    calls = []
    trk = SimpleNamespace(
        message_inbox=lambda to: calls.append('inbox') or backlog_page(944),
        list_messages=lambda *a, **k: calls.append('list') or pytest.fail('whole mailbox listed'))
    box = MessageGraphInbox(FakeLegacy([]), trk, legacy_read=False)
    total, rows = box.unread_view('lead', limit=100, oldest_first=oldest_first)
    assert calls == ['inbox']
    assert total == 944 and len(rows) == 50
    assert rows[0].id == ('msg-0' if oldest_first else 'msg-49')


def test_the_native_page_fills_the_bounded_view_budget():
    """The disposition-filtered view refuses a page shorter than it asked for
    while more exist; the native page therefore carries the view's 50 rows."""
    trk, calls = tracker([ok({}), ok(backlog_page(944))])
    assert len(trk.message_inbox('lead')['messages']) == 50
    assert calls[-1] == ('msg', 'inbox', '--to', 'lead', '--limit', '50', '--json')


def test_cli_plain_listing_reads_one_bounded_page(monkeypatch, capsys, tmp_path):
    from shantytown import cli
    from shantytown.inbox_disposition import ControlledInbox, Dispositions
    calls = []
    trk = SimpleNamespace(
        message_inbox=lambda to: calls.append('inbox') or backlog_page(944),
        list_messages=lambda *a, **k: calls.append('list') or pytest.fail('whole mailbox listed'))
    box = ControlledInbox(MessageGraphInbox(FakeLegacy([]), trk, legacy_read=False),
                          Dispositions(tmp_path, 'beads'))
    monkeypatch.setattr(cli, '_inbox', lambda *a, **k: box)
    a = SimpleNamespace(count=False, read=False, read_id=[], dry_run=False, root=str(tmp_path))
    assert cli._inbox_read(a, 'lead') == cli.OK
    out = capsys.readouterr().out
    assert calls == ['inbox']
    assert 'showing 50 of 944' in out and '944 unread' in out


def test_read_id_selection_is_exact_never_the_unread_listing():
    shown = []
    def show(ident):
        shown.append(ident)
        from shantytown.answer import Answer
        return Answer.complete_read(dict(id=ident, to='lead', text='x', read_at=None),
                                    how='exact fixture')
    trk = SimpleNamespace(get_message=show,
                          list_messages=lambda *a, **k: pytest.fail('whole mailbox listed'))
    box = MessageGraphInbox(FakeLegacy([]), trk, legacy_read=False)
    assert [m.id for m in box.unread_selected('lead', ['msg-7', 'msg-7'])] == ['msg-7']
    assert shown == ['msg-7']


@pytest.mark.parametrize('row', [dict(to='other', read_at=None),
                                 dict(to='lead', read_at='2026-12-01T00:00:00Z')])
def test_read_id_selection_omits_foreign_or_already_read_receipts(row):
    from shantytown.answer import Answer
    trk = SimpleNamespace(get_message=lambda i: Answer.complete_read(
        dict(id=i, text='x', **row), how='exact fixture'))
    box = MessageGraphInbox(FakeLegacy([]), trk, legacy_read=False)
    assert box.unread_selected('lead', ['msg-7']) == []


def test_read_id_selection_failure_is_unknown_not_absent():
    def show(ident):
        raise RuntimeError('sd msg show failed: HTTP 503')
    box = MessageGraphInbox(FakeLegacy([]), SimpleNamespace(get_message=show), legacy_read=False)
    with pytest.raises(RuntimeError, match='UNKNOWN'):
        box.unread_selected('lead', ['msg-7'])


@pytest.fixture
def guarded_inbox(tmp_path, monkeypatch):
    from shantytown import cli
    from shantytown.inbox_disposition import ControlledInbox, Dispositions

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setenv('ST_INBOX_COUNT_TTL', '0')
    state = SimpleNamespace(total=51, error=None, calls=[])

    def sd(*args):
        state.calls.append(args)
        if args == ('msg', 'inbox', '--help'):
            return ok({})
        if args[:2] == ('msg', 'inbox'):
            assert args[2:5] == ('--to', 'lead', '--limit')
            limit = int(args[5])
            if not 1 <= limit <= 50 or state.error:
                return SimpleNamespace(returncode=1, stdout='', stderr=state.error or 'limit 1..50')
            return ok(backlog_page(state.total, limit))
        if args[:2] == ('msg', 'show'):
            return ok(dict(id=args[2], to='other' if args[2] == 'msg-foreign' else 'lead',
                           text='outside page', read_at=None))
        if args == ('msg', 'read', 'msg-50', '--all-windows', '--json'):
            return ok([dict(id='msg-50', marked=True)])
        pytest.fail(f'unexpected sd call {args}')

    trk = object.__new__(SdTracker)
    trk._bd = sd
    trk.prove_store = lambda: SimpleNamespace(quipu_url=None)
    box = ControlledInbox(MessageGraphInbox(FakeLegacy([]), trk, legacy_read=False),
                          Dispositions(tmp_path, 'beads'))
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    return state, box, SimpleNamespace(count=False, read=False, read_id=[], dry_run=False,
                                       root=str(tmp_path))


@pytest.mark.parametrize('total', [0, 1, 50, 51, 355, 470])
def test_native_listing_and_count_agree(guarded_inbox, capsys, total):
    from shantytown import cli

    state, _, args = guarded_inbox
    state.total = total
    assert cli._inbox_read(args, 'lead') == cli.OK
    out = capsys.readouterr().out
    assert out.count('  msg-') == min(50, total)
    assert (f'{total} unread.' if total else 'no unread messages') in out
    assert (f'showing 50 of {total}' in out) == (total > 50)
    args.count = True
    assert cli._inbox_read(args, 'lead') == cli.OK
    assert capsys.readouterr().out == f'{total}\n'
    assert state.calls[1:] == [('msg', 'inbox', '--to', 'lead', '--limit', '50', '--json')] * 2


@pytest.mark.parametrize('count', [False, True])
def test_native_failure_never_reports_empty(guarded_inbox, capsys, count):
    from shantytown import cli

    state, _, args = guarded_inbox
    state.error = 'HTTP 503'
    args.count = count
    assert cli._inbox_read(args, 'lead') == cli.CANNOT_TELL
    out = capsys.readouterr()
    assert not out.out and '503' in out.err
    assert len(state.calls) == 2


def test_native_ack_outside_page_checks_recipient_before_writing(guarded_inbox):
    state, box, _ = guarded_inbox
    assert box.unread_view('lead')[0] == 51
    with pytest.raises(RuntimeError, match='no such message to this recipient'):
        box.mark_read('lead', ['msg-50', 'msg-foreign'])
    assert all(call[1] != 'read' for call in state.calls)
    assert [m.id for m in box.mark_read('lead', ['msg-50'])] == ['msg-50']
    assert [call[1] for call in state.calls] == ['inbox', 'inbox', 'show', 'show', 'show', 'read']


@pytest.mark.parametrize('limit', [0, 51, True])
def test_invalid_native_limits_never_reach_sd(limit):
    trk, calls = tracker([])
    with pytest.raises(ValueError, match='1..50'):
        trk.message_inbox('lead', limit=limit)
    assert not calls
