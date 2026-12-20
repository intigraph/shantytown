"""Retained pointers must not rehydrate recipient history for each record."""
import json
from subprocess import CompletedProcess

import pytest

from shantytown import delivery, sd
from shantytown.inbox import MessageGraphInbox
from test_delivery_custody import fixtures, records, QUEUED, READY

# Exercise the real adapter; every subprocess is intercepted below.
pytestmark = pytest.mark.real_store


@pytest.fixture(params=['native', 'compatibility'])
def receipt_seam(tmp_path, monkeypatch, request):
    from shantytown import inbox_snapshot

    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))

    class WatermarkReply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return json.dumps({'store_id': 'receipt-test', 'watermark_tx': 1}).encode()

    # The native inbox now certifies its list through HTTP as well as the SDK.
    # Keep both transports local so receipt tests reach the exact-ID checks.
    monkeypatch.setattr(inbox_snapshot, 'urlopen', lambda *a, **k: WatermarkReply())
    panes, calls, card, reg, legacy = fixtures(tmp_path, monkeypatch, state=None)
    tracker = sd.SdTracker(quipu='https://example.test', prefix='test')
    monkeypatch.setattr(tracker, 'prove_store', lambda: sd.StoreProof(
        '--quipu', None, 'https://example.test', 'test', 'https://example.test/project'))
    rows, commands = {}, []
    fault = {}

    def run(cmd, **options):
        commands.append(cmd)
        start = cmd.index('msg')
        args = cmd[start:]
        if args[1] == 'inbox':
            if request.param == 'compatibility':
                return CompletedProcess(cmd, 1, '', "error: unrecognized subcommand 'inbox'")
            if '--help' in args:
                return CompletedProcess(cmd, 0, 'counted inbox', '')
            if fault.get('timeout'):
                return CompletedProcess(cmd, 1, '', 'HTTP 408 query timeout')
            values = [] if fault.get('hide_unread') else [
                v for v in rows.values() if v.get('read_at') is None]
            limit = int(args[args.index('--limit') + 1])
            page = dict(messages=values[:limit], total=len(values), returned=min(limit, len(values)),
                        has_more=len(values) > limit, to='worker', since='2026-01-01T00:00:00Z',
                        windows=[None])
            return CompletedProcess(cmd, 0, json.dumps(page), '')
        if args[1] == 'show':
            if fault.get('error'):
                raise fault['error']
            if fault.get('ambiguous'):
                return CompletedProcess(cmd, 8, '', 'ambiguous message binding')
            row = rows.get(args[2])
            if row is None:
                return CompletedProcess(cmd, 3, '', 'missing or ambiguous binding')
            return CompletedProcess(cmd, 0, json.dumps(row), '')
        if args[1] == 'list':
            values = list(rows.values())
            if '--unread' in args:
                values = [] if fault.get('hide_unread') else [v for v in values if v.get('read_at') is None]
            return CompletedProcess(cmd, 0, json.dumps(values), '')
        pytest.fail('unexpected mutation: ' + repr(args))

    monkeypatch.setattr(sd.subprocess, 'run', run)
    monkeypatch.setattr(panes, 'send', lambda *a, **k: pytest.fail('must not resend'))
    monkeypatch.setattr(panes, 'submit_owned', lambda *a, **k: pytest.fail('must not submit'))
    box = MessageGraphInbox(legacy, tracker)

    def retain(number=1):
        for i in range(number):
            with delivery.Custody(tmp_path, 'worker') as custody:
                custody.begin('retained body ' + str(i), 17.0)
                custody.finish('queued')
                marker = '[st delivery ' + custody.record['id'] + ']'
                ident = 'msg-pointer-' + str(i)
                custody.record.update(pointer=ident, receipt_marker=marker, pointer_state='recorded')
                custody.save(custody.record)
                rows[ident] = dict(id=ident, to='worker', text=marker + ' retained',
                                   read_at='2026-01-01T00:00:00Z', expires_at='2025-01-01T00:00:00Z')

    def observe(screen=QUEUED):
        selected = box
        if fault.get('controlled'):
            from shantytown.inbox_disposition import ControlledInbox, Dispositions
            selected = ControlledInbox(box, Dispositions(tmp_path, 'message-graph'))
        return delivery.supervise(tmp_path, reg, card, panes, selected, screen, now=1000)

    return rows, commands, fault, retain, observe


@pytest.mark.parametrize('controlled', [False, True])
def test_twelve_retained_receipts_use_exact_sd_transport_not_history(receipt_seam, tmp_path, controlled):
    rows, commands, fault, retain, observe = receipt_seam
    fault['controlled'] = controlled
    retain(12)
    # An unrelated same-marker receipt must not replace the known pointer.
    rows['msg-other'] = dict(rows['msg-pointer-0'], id='msg-other')
    observe()
    history = [c for c in commands if 'list' in c and '--unread' not in c]
    shows = [c for c in commands if 'show' in c]
    print(f'retained12 history_lists={len(history)} exact_shows={len(shows)}')
    assert history == []
    assert {r['state'] for r in records(tmp_path)} == {'acknowledged'}
    assert len(shows) == 12
    assert all('--all-windows' in c for c in shows)


@pytest.mark.parametrize('case', ['deleted', 'malformed', 'foreign', 'wrong-id', 'wrong-marker',
                                  'unread', 'transport', 'ambiguous-binding'])
def test_uncertain_exact_receipt_never_scans_or_acknowledges(receipt_seam, tmp_path, case):
    rows, commands, fault, retain, observe = receipt_seam
    retain()
    row = rows['msg-pointer-0']
    # A different read receipt with the same marker cannot authorize this ID.
    rows['msg-other'] = dict(row, id='msg-other')
    if case == 'deleted':
        rows.pop('msg-pointer-0')
    elif case == 'ambiguous-binding':
        fault['ambiguous'] = True
    elif case == 'malformed':
        row.pop('text')
    elif case == 'foreign':
        row['to'] = 'other'
    elif case == 'wrong-id':
        row['id'] = 'msg-other'
    elif case == 'wrong-marker':
        row['text'] = 'another marker'
    elif case == 'unread':
        # Hide this from unread presentation, retaining an exact unread receipt.
        row['read_at'] = None
        fault['hide_unread'] = True
    else:
        fault['error'] = TimeoutError('transport UNKNOWN')
    observe(QUEUED if case == 'unread' else READY)
    assert records(tmp_path)[0]['state'] == 'queued'
    assert records(tmp_path)[0]['pointer'] == 'msg-pointer-0'
    assert not any('list' in c and '--unread' not in c for c in commands)
    assert len([c for c in commands if 'show' in c]) == 1


@pytest.mark.parametrize('receipt_seam', ['native'], indirect=True)
@pytest.mark.parametrize('controlled', [False, True])
@pytest.mark.parametrize('timeout', [False, True])
def test_supervision_never_widens_a_partial_or_failed_page(receipt_seam, tmp_path, timeout, controlled):
    rows, commands, fault, retain, observe = receipt_seam
    fault.update(controlled=controlled, timeout=timeout)
    for i in range(1200):
        ident = f'msg-backlog-{i}'
        rows[ident] = dict(id=ident, to='worker', text='unrelated')
    retain()
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin('pending', 17.0)
        custody.finish('queued')
        rows['msg-tail'] = dict(id='msg-tail', to='worker', text='pending')
    observe(QUEUED)
    assert not any('list' in c for c in commands)
    pages = [c for c in commands if 'inbox' in c and '--help' not in c]
    assert len(pages) == 1 and pages[0][pages[0].index('--limit') + 1] == '50'
    pending = next(r for r in records(tmp_path) if r['text'] == 'pending')
    assert pending['state'] == 'queued' and not pending.get('pointer_state')
    known = next(r for r in records(tmp_path) if r.get('pointer'))
    assert known['state'] == ('queued' if timeout else 'acknowledged')
