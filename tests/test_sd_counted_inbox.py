"""Counted native pages never imply exhaustive message coverage."""
import json
from types import SimpleNamespace

import pytest

from shantytown.sd import SdTracker
from shantytown.inbox import MessageGraphInbox
from test_message_graph_inbox import FakeLegacy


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
    value['messages'] *= 1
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
