"""Recipient decisions silence delivery, not the underlying incident or evidence."""
import argparse
import json
from types import SimpleNamespace

import pytest

from shantytown import cli
from shantytown.inbox import FilesInbox, Message
from shantytown.inbox_disposition import ControlledInbox, Dispositions, deadline


def setup(tmp_path):
    raw = FilesInbox(tmp_path / 'inbox')
    state = Dispositions(tmp_path, 'files')
    return raw, state, ControlledInbox(raw, state)


def test_34_duplicate_bodies_remain_evidence_but_ack_hides_all(tmp_path):
    raw, state, box = setup(tmp_path)
    messages = [raw.deliver('lead', 'CVE stale [cve:74def8e4]', 'alerting') for _ in range(34)]
    assert len(box.unread('lead')) == 34  # red-side measured baseline
    state.set(messages[0], 'ack', 'already tracked on the security item')
    assert ControlledInbox(raw, Dispositions(tmp_path, 'files')).unread('lead') == []
    assert len(raw.unread('lead')) == 34  # no mass close, incident write or data deletion
    assert raw.find_delivery_receipt('lead', 'CVE', messages[0].id) == messages[0]


def test_defer_releases_only_original_at_deadline_then_receipt_ack_retires_it(tmp_path, monkeypatch):
    raw, state, box = setup(tmp_path)
    original = raw.deliver('lead', 'same body', 'alerting')
    state.set(original, 'defer', 'await maintenance', until=200, now=100)
    duplicates = [raw.deliver('lead', 'same body', 'alerting') for _ in range(33)]
    monkeypatch.setattr('shantytown.inbox_disposition.time.time', lambda: 199)
    assert box.unread('lead') == []
    monkeypatch.setattr('shantytown.inbox_disposition.time.time', lambda: 200)
    assert box.unread('lead') == [original]
    box.mark_read('lead', [original.id])
    assert box.unread('lead') == []
    assert len(raw.unread('lead')) == len(duplicates)


def test_changed_subject_sender_recipient_or_backend_is_not_suppressed(tmp_path):
    raw, state, box = setup(tmp_path)
    message = raw.deliver('lead', 'old body', 'alerting')
    state.set(message, 'ack', 'handled')
    changed = raw.deliver('lead', 'new severity or findings', 'alerting')
    sender = raw.deliver('lead', 'old body', 'human')
    recipient = raw.deliver('worker', 'old body', 'alerting')
    assert box.unread('lead') == [changed, sender]
    assert box.unread('worker') == [recipient]
    assert Dispositions(tmp_path, 'seeds').visible(message)


def test_legacy_attributed_sender_matches_metadata_but_not_other_sender(tmp_path):
    _, state, _ = setup(tmp_path)
    m = Message('old', 'lead', '[from alerting] body', None)
    state.set(m, 'ack', 'handled')
    assert not state.visible(Message('new', 'lead', m.body, 'alerting'))
    assert state.visible(Message('new', 'lead', m.body, 'other'))


@pytest.mark.parametrize('value', [None, '', '2030-01-01', 'nan', '1970-01-01T00:00:00Z'])
def test_deadline_requires_bounded_future_timezone(value):
    with pytest.raises(ValueError):
        deadline(value, now=100)


def test_corrupt_state_never_claims_quiet_or_overwrites_prior_decision(tmp_path):
    raw, state, box = setup(tmp_path)
    m = raw.deliver('lead', 'body', 'sender')
    state.set(m, 'ack', 'handled')
    state._path(m).write_text('{}')
    with pytest.raises(ValueError):
        box.unread('lead')
    with pytest.raises(ValueError):
        state.set(m, 'ack', 'new reason')
    assert state._path(m).read_text() == '{}'


def args(root, **changes):
    base = dict(root=root, backend='files', agent='lead', message=[], dry_run=False,
                ack_id=None, defer_id=None, until=None, reason='tracked elsewhere')
    return argparse.Namespace(**(base | changes))


def test_cli_recipient_owns_disposition_and_dry_run_has_no_writes(tmp_path, monkeypatch):
    raw, state, box = setup(tmp_path)
    m = raw.deliver('lead', 'body', 'alerting')
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    monkeypatch.setenv('SHANTY_AGENT', 'other')
    assert cli._inbox_dispose(args(tmp_path, ack_id=m.id)) == cli.REFUSED
    monkeypatch.setenv('SHANTY_AGENT', 'lead')
    assert cli._inbox_dispose(args(tmp_path, ack_id=m.id, dry_run=True)) == cli.OK
    assert not state.directory.exists()
    assert cli._inbox_dispose(args(tmp_path, ack_id=m.id)) == cli.OK
    assert box.unread('lead') == []
    assert raw.unread('lead') == [m]


def test_cli_missing_receipt_or_defer_deadline_refuses_without_write(tmp_path, monkeypatch):
    raw, state, box = setup(tmp_path)
    m = raw.deliver('lead', 'body', 'alerting')
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    monkeypatch.setenv('SHANTY_AGENT', 'lead')
    assert cli._inbox_dispose(args(tmp_path, ack_id='missing')) == cli.REFUSED
    assert cli._inbox_dispose(args(tmp_path, defer_id=m.id)) == cli.REFUSED
    assert not state.directory.exists()


def test_durable_sender_repeats_do_not_persist_or_submit_even_after_defer_expiry(tmp_path, monkeypatch):
    raw, state, box = setup(tmp_path)
    m = raw.deliver('lead', 'body', 'alerting')
    state.set(m, 'defer', 'wait', now=100, until=200)
    monkeypatch.setenv('SHANTY_AGENT', 'alerting')
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    monkeypatch.setattr('shantytown.inbox_disposition.time.time', lambda: 250)
    card = SimpleNamespace(name='lead', host=None, pane='pane', role='worker')
    class Panes:
        def exists(self, pane): return True
        def send(self, *a): raise AssertionError('suppressed repeat must not type')
    for _ in range(34):
        assert cli._inbox_durable(args(tmp_path), card, 'body', Panes()) == cli.OK
    assert raw.unread('lead') == [m]
    assert box.unread('lead') == [m]  # original ready for ordinary delivery


def test_bounded_view_keeps_stored_count_and_selected_reader_filters(tmp_path):
    raw, state, box = setup(tmp_path)
    m = raw.deliver('lead', 'body', 'sender')
    state.set(m, 'ack', 'handled')
    assert box.unread_view('lead') == (1, [])
    assert box.unread_selected('lead', [m.id]) == []


def test_already_delivered_receipt_can_be_acked_or_deferred_and_wakes_once(tmp_path, monkeypatch):
    raw, state, box = setup(tmp_path)
    m = raw.deliver('lead', 'already live', 'alerting')
    raw.mark_read('lead', [m.id])
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    monkeypatch.setenv('SHANTY_AGENT', 'lead')
    monkeypatch.setattr('shantytown.inbox_disposition.time.time', lambda: 100)
    assert cli._inbox_dispose(args(tmp_path, defer_id=m.id,
        until='1970-01-01T00:03:20Z')) == cli.OK
    assert box.unread('lead') == []
    monkeypatch.setattr('shantytown.inbox_disposition.time.time', lambda: 200)
    assert [v.id for v in box.unread('lead')] == [m.id]
    assert [v.id for v in box.mark_read('lead', [m.id])] == [m.id]
    assert box.unread('lead') == []
    assert raw.get_message('lead', m.id).read
    assert cli._inbox_dispose(args(tmp_path, ack_id=m.id)) == cli.OK


def test_exact_receipt_reader_refuses_foreign_receipt(tmp_path):
    raw, _, _ = setup(tmp_path)
    m = raw.deliver('other', 'private', 'sender')
    with pytest.raises(ValueError):
        raw.get_message('lead', m.id)


def test_native_exact_receipt_reader_and_message_graph_no_mailbox_scan(tmp_path, monkeypatch):
    import subprocess
    from shantytown.sd import SdTracker
    from shantytown.inbox import MessageGraphInbox
    from shantytown.answer import Answer
    calls = []
    row = dict(id='msg-exact', to='lead', text='native', read_at='2026-11-14T00:00:00Z', **{'from':'sender'})
    tracker = object.__new__(SdTracker)
    def execute(*argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(row), '')
    monkeypatch.setattr(tracker, '_bd', execute)
    native = MessageGraphInbox(None, tracker)
    message = native.get_message('lead', 'msg-exact')
    assert message.read and message.body == 'native'
    assert calls == [('msg', 'show', 'msg-exact', '--all-windows', '--json')]
    with pytest.raises(ValueError):
        native.get_message('other', 'msg-exact')
    row['id'] = 'msg-wrong'
    with pytest.raises(RuntimeError):
        native.get_message('lead', 'msg-exact')


def test_tracker_exact_receipt_reader_includes_closed_but_checks_owner(tmp_path):
    from shantytown.files import FilesTracker, items
    from shantytown.inbox import TrackerInbox
    tracker = FilesTracker(tmp_path / 'items')
    box = TrackerInbox(tracker, lambda: items(tracker))
    message = box.deliver('lead', 'old receipt', 'sender')
    box.mark_read('lead', [message.id])
    assert box.get_message('lead', message.id).read
    with pytest.raises(ValueError):
        box.get_message('other', message.id)


@pytest.mark.parametrize('body', ['same unprefixed body', '[from credential-sender] same body'])
@pytest.mark.parametrize('native_sender,readable', [('credential-sender', True), ('changed-sender', True), ('credential-sender', False)])
def test_unknown_declared_sender_binds_native_receipt_before_live(tmp_path, monkeypatch, native_sender, readable, body):
    raw, state, _ = setup(tmp_path)
    original = raw.deliver('lead', body, 'credential-sender')
    state.set(original, 'ack', 'handled')
    class NativeBox:
        def deliver(self, to, body, frm=None):
            assert frm is None
            # The native default sender is supplied by the credential, not env.
            return raw.deliver(to, body, native_sender)
        def get_message(self, to, ident):
            if not readable:
                raise RuntimeError('exact native read UNKNOWN')
            return raw.get_message(to, ident)
        def mark_read(self, to, ids=None):
            return raw.mark_read(to, ids)
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: NativeBox())
    monkeypatch.setattr(cli, '_looks_stranded', lambda *a: False)
    sent = []
    class Panes:
        def exists(self, pane): return True
        def send(self, pane, text): sent.append(text)
    card = SimpleNamespace(name='lead', host=None, pane='pane', role='worker')
    assert cli._inbox_durable(args(tmp_path), card, original.body, Panes()) == cli.OK
    assert sent == ([original.body] if readable and native_sender == 'changed-sender' else [])
    assert raw.get_message('lead', original.id) == original


def test_ordinary_cli_read_reaches_changed_finding_after_retained_ack_batch(tmp_path, monkeypatch, capsys):
    from test_inbox_read_progress import args as read_args
    raw, state, box = setup(tmp_path)
    duplicates = [raw.deliver('lead', 'same finding', 'alerting') for _ in range(34)]
    state.set(duplicates[0], 'ack', 'tracked')
    changed = raw.deliver('lead', 'changed critical finding', 'alerting')
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    assert cli._inbox_read(read_args(), 'lead') == cli.OK
    assert 'changed critical finding' in capsys.readouterr().out
    assert {m.id for m in raw.unread('lead')} == {m.id for m in duplicates}
    assert raw.get_message('lead', changed.id).read
    assert cli._inbox_read(read_args(), 'lead') == cli.OK
    assert {m.id for m in raw.unread('lead')} == {m.id for m in duplicates}


@pytest.mark.parametrize('oldest_first', [False, True])
def test_native_window_expands_until_eligible_batch(tmp_path, oldest_first):
    raw, state, _ = setup(tmp_path)
    hidden = Message('hidden', 'lead', 'handled', 'sender')
    state.set(hidden, 'ack', 'tracked')
    rows = [Message(str(i), 'lead', hidden.body, hidden.frm) for i in range(34)]
    rows += [Message(str(i), 'lead', f'changed {i}', 'sender') for i in range(34, 54)]
    calls = []
    class Native:
        def unread_view(self, me, *, limit, oldest_first):
            calls.append((limit, oldest_first))
            return len(rows), rows[:limit]
    box = ControlledInbox(Native(), state)
    total, selected = box.unread_view('lead', limit=15, oldest_first=oldest_first)
    assert total == 54
    assert selected == rows[34:49]
    assert calls == [(15, oldest_first), (30, oldest_first), (60, oldest_first)]


def test_native_scan_budget_exhaustion_is_cli_unknown_without_ack(tmp_path, monkeypatch, capsys):
    from test_inbox_read_progress import args as read_args
    _, state, _ = setup(tmp_path)
    hidden = Message('hidden', 'lead', 'handled', 'sender')
    state.set(hidden, 'ack', 'tracked')
    calls = []
    class Native:
        def unread_view(self, me, *, limit, oldest_first):
            calls.append(limit)
            return 101, [Message(str(i), 'lead', hidden.body, hidden.frm) for i in range(limit)]
        def mark_read(self, *a, **kw):
            pytest.fail('UNKNOWN selection must not acknowledge anything')
    box = ControlledInbox(Native(), state)
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    assert cli._inbox_read(read_args(), 'lead') == cli.CANNOT_TELL
    output = capsys.readouterr()
    assert 'selection UNKNOWN' in output.err
    assert 'Repeat' not in output.out
    assert calls == [15, 30, 60, 100]


@pytest.mark.parametrize('decision', ['ack', 'defer'])
def test_cli_processing_then_exact_receipt_read(tmp_path, monkeypatch, capsys, decision):
    from datetime import datetime, timedelta, timezone
    from shantytown import inbox_count_cache

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setenv('ST_INBOX_COUNT_TTL', '180')
    monkeypatch.setenv('SHANTY_AGENT', 'reader')
    raw, state, box = setup(tmp_path)
    message = raw.deliver('reader', 'incident', 'sender')
    foreign = raw.deliver('other', 'private', 'sender')

    def run(*args, expected=cli.OK):
        assert cli.main(['--root', str(tmp_path), '--backend', 'files', 'inbox', *args]) == expected
        return capsys.readouterr().out.strip()

    assert run('--count') == '1'
    assert inbox_count_cache.get('reader') == 1
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    extra = ['--until', tomorrow.isoformat()] if decision == 'defer' else []
    assert 'verified' in run(f'--{decision}-id', message.id, '--reason', 'tracked', *extra)
    assert inbox_count_cache.get('reader') is None
    assert run('--count') == '1'
    assert 'incident' not in run('--read')
    run('--read-id', message.id, '--read-id', foreign.id, expected=cli.REFUSED)
    assert raw.unread('reader') == [message]
    assert run('--count') == '1'
    assert 'incident' in run('--read-id', message.id)
    assert inbox_count_cache.get('reader') is None
    assert run('--count') == '0'
    assert raw.get_message('reader', message.id).read
    assert state.get(message)['state'] == decision
    run('--read-id', message.id, expected=cli.REFUSED)
    raw.deliver('reader', 'incident', 'sender')
    assert box.unread('reader') == []
