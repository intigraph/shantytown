"""Replay a lost Enter, queued preview, and foreign draft through real seams."""
import json
from types import SimpleNamespace

import pytest

from shantytown import delivery, tmux
from shantytown.events import FilesEvents
from shantytown.inbox import FilesInbox, Message
from test_codex_submission import transport, keys, READY, OWNED, BUSY, QUEUED, BODY

IDLE_QUEUE = QUEUED.replace('Working (1s • esc to interrupt)\n', '')


def local(monkeypatch, tmp_path, frames):
    panes, calls = transport(monkeypatch, frames)
    panes.delivery_root = tmp_path
    # Screen-only fixture: no native runtime settings or transcript exists.
    monkeypatch.setattr(panes, 'cmdline', lambda _: None)
    monkeypatch.setattr(panes, 'runtime_identity', lambda _: 'fixture-runtime')
    monkeypatch.setattr(panes, 'session_created', lambda _: 17.0)
    return panes, calls


def records(root):
    return [json.loads(p.read_text()) for p in (root / 'delivery').glob('send-*.json')]


def test_lost_enter_is_retried_once_then_only_owned_text_is_cleared(monkeypatch, tmp_path):
    panes, calls = local(monkeypatch, tmp_path, [READY, OWNED])
    original = panes.capture
    monkeypatch.setattr(panes, 'capture', lambda *a, **kw:
                        READY if any(c[-1] == 'C-u' for c in keys(calls)) else original(*a, **kw))
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls)] == [BODY, 'Enter', 'Enter', 'C-e', 'C-u']
    [record] = records(tmp_path)
    assert record['state'] == 'cleared'
    assert record['text'] == BODY
    assert (tmp_path / 'delivery').stat().st_mode & 0o777 == 0o700
    assert next((tmp_path / 'delivery').glob('send-*.json')).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('foreign', [OWNED.replace(BODY, 'Human draft'), READY, 'unreadable'])
def test_foreign_or_unknown_composer_is_never_cleared(monkeypatch, tmp_path, foreign):
    panes, calls = local(monkeypatch, tmp_path, [READY, OWNED, OWNED, OWNED,
                                               OWNED, foreign])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert not any(c[-1] in ('C-e', 'C-u') for c in keys(calls))


def test_human_draft_before_send_has_no_custody_or_keys(monkeypatch, tmp_path):
    panes, calls = local(monkeypatch, tmp_path, [OWNED.replace(BODY, 'Human draft')])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert keys(calls) == []
    assert records(tmp_path) == []


def test_busy_deferral_cannot_close_durable_pointer(monkeypatch, tmp_path, capsys):
    from shantytown import cli
    panes, calls = local(monkeypatch, tmp_path, [BUSY, QUEUED])
    box = FilesInbox(tmp_path / 'inbox')
    monkeypatch.setattr(cli, '_inbox', lambda *a, **kw: box)
    monkeypatch.setattr(panes, 'exists', lambda _: True)
    args = SimpleNamespace(root=tmp_path, agent='worker', backend='files', dry_run=False)
    card = SimpleNamespace(name='worker', pane='worker', host=None)
    assert cli._inbox_durable(args, card, BODY, panes) == cli.OK
    assert len(box.unread('worker')) == 1
    assert 'UNVERIFIED' in capsys.readouterr().out
    assert records(tmp_path)[0]['state'] == 'deferred'
    assert keys(calls) == []


def test_no_persistence_means_no_typing(monkeypatch, tmp_path):
    panes, calls = local(monkeypatch, tmp_path, [READY])
    monkeypatch.setattr(delivery.Custody, 'save', lambda *_: (_ for _ in ()).throw(OSError('full')))
    with pytest.raises(tmux.PaneSubmissionUnverified, match='check delivery and custody before retrying'):
        panes.send('worker', BODY)
    assert keys(calls) == []


@pytest.mark.parametrize('session', [None, 99.0])
def test_unknown_or_changed_session_never_authorizes_clear(monkeypatch, tmp_path, session):
    panes, calls = local(monkeypatch, tmp_path, [READY, OWNED])
    births = iter([17.0, session, session])
    monkeypatch.setattr(panes, 'session_created', lambda _: next(births, session))
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert not any(c[-1] in ('C-e', 'C-u') for c in keys(calls))


def test_opaque_multiline_notice_is_retained_without_clear(monkeypatch, tmp_path):
    body = BODY + '\nSecond line'
    panes, calls = local(monkeypatch, tmp_path, [READY, OWNED.replace(BODY, '[Pasted Content 1233 chars]')])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', body)
    assert not any(c[-1] in ('C-e', 'C-u') for c in keys(calls))
    assert records(tmp_path)[0]['text'] == body


def fixtures(tmp_path, monkeypatch, *, state='queued', messages=None):
    from shantytown.files import FilesRegistry
    from shantytown.protocols import Agent
    panes, calls = local(monkeypatch, tmp_path, [READY])
    monkeypatch.setattr(panes, 'exists', lambda _: False)
    card = Agent('worker', pane='worker', reports_to='lead', harness='codex')
    reg = FilesRegistry(tmp_path / 'crew')
    reg.set(card)
    reg.set(Agent('lead', role='lead', pane='lead', reports_to='admin'))
    reg.set(Agent('admin', role='administrator', pane='admin'))
    box = FilesInbox(tmp_path / 'inbox')
    for text in messages or []:
        box.deliver('worker', text)
    if state:
        with delivery.Custody(tmp_path, 'worker') as c:
            c.begin(BODY, 17.0)
            c.finish(state)
    return panes, calls, card, reg, box


def observe(root, fixtures, screen, now):
    panes, _, card, reg, box = fixtures
    return delivery.supervise(root, reg, card, panes, box, screen, now=now)


def test_queue_retains_one_pointer_and_escalates_once_via_normal_event_drain(tmp_path, monkeypatch):
    from shantytown.stop_event import _compose_governance
    f = fixtures(tmp_path, monkeypatch)
    observe(tmp_path, f, QUEUED, 1000)
    assert len(f[-1].unread('worker')) == 1
    observe(tmp_path, f, QUEUED, 1299)
    events = FilesEvents(tmp_path / 'events')
    assert events.pending('lead') == []
    observe(tmp_path, f, IDLE_QUEUE, 1300)
    observe(tmp_path, f, IDLE_QUEUE, 1600)
    [event] = events.drain('lead')
    assert event.reason == 'delivery-stalled'
    assert 'busy=False' in event.detail
    assert 'box=' in event.detail
    assert 'WORKING UNTRACKED' not in _compose_governance([event], 1600)
    assert 'Unconfirmed message delivery' in _compose_governance([event], 1600)
    assert events.drain('lead') == []
    observe(tmp_path, f, QUEUED, 1900)
    assert events.pending('lead') == []
    assert len(f[-1].unread('worker')) == 1
    assert keys(f[1]) == []


def test_idle_legacy_inbox_alerts_without_touching_human_draft(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None, messages=['old message'])
    screen = OWNED.replace(BODY, 'Human draft')
    observe(tmp_path, f, screen, 1000)
    observe(tmp_path, f, screen, 1300)
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1
    assert keys(f[1]) == []


def test_recorded_pointer_is_reused_not_duplicated(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, messages=[BODY])
    observe(tmp_path, f, QUEUED, 1000)
    observe(tmp_path, f, QUEUED, 1100)
    assert len(f[-1].unread('worker')) == 1


def test_indeterminate_pointer_write_is_not_repeated(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch)
    calls = []
    def timed_out(*a, **kw):
        calls.append(a)
        raise TimeoutError('unknown commit')
    monkeypatch.setattr(f[-1], 'deliver', timed_out)
    with pytest.raises(TimeoutError):
        observe(tmp_path, f, QUEUED, 1000)
    observe(tmp_path, f, QUEUED, 1300)
    assert len(calls) == 1


def test_cleared_notice_gets_one_redelivery_and_closes_only_its_pointer(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state='cleared')
    sent = []
    monkeypatch.setattr(f[0], 'send', lambda pane, body: sent.append((pane, body)))
    observe(tmp_path, f, READY, 1000)
    observe(tmp_path, f, READY, 1300)
    assert sent == [('worker', BODY)]
    assert f[-1].unread('worker') == []
    assert records(tmp_path)[0]['state'] == 'delivered'


def test_reused_session_never_redelivers(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state='cleared')
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99)
    monkeypatch.setattr(f[0], 'send', lambda *_: pytest.fail('wrong session'))
    observe(tmp_path, f, READY, 1000)
    # aegis-u2s: a body from another session ends custody as 'orphaned'; the
    # guarantee is unchanged: it is never redelivered (send would fail above).
    assert records(tmp_path)[0]['state'] == 'orphaned'


def test_failed_redelivery_is_not_retried_on_next_tend(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state='cleared')
    calls = []
    def fail(*a):
        calls.append(a)
        raise tmux.PaneSubmissionUnverified('not observed')
    monkeypatch.setattr(f[0], 'send', fail)
    observe(tmp_path, f, READY, 1000)
    observe(tmp_path, f, READY, 1300)
    assert len(calls) == 1
    assert len(f[-1].unread('worker')) == 1
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1


def test_inbox_outage_still_reaches_independent_admin_event(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch)
    monkeypatch.setattr(f[-1], 'unread', lambda _: (_ for _ in ()).throw(TimeoutError()))
    observe(tmp_path, f, IDLE_QUEUE, 1000)
    observe(tmp_path, f, IDLE_QUEUE, 1300)
    [event] = FilesEvents(tmp_path / 'events').pending('lead')
    assert 'unread=UNKNOWN' in event.detail
    assert records(tmp_path)[0]['state'] == 'queued'


def test_attr_stripped_or_ghost_body_cannot_authorize_cleanup():
    from shantytown.triage import strip_attrs
    assert not tmux._codex_owned_input(strip_attrs(OWNED), BODY)
    assert not tmux._codex_owned_input(READY, 'Ask Codex to do anything')


def test_acknowledged_episode_rearms_only_for_new_backlog(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None, messages=['old'])
    observe(tmp_path, f, READY, 1000)
    observe(tmp_path, f, READY, 1300)
    events = FilesEvents(tmp_path / 'events')
    assert len(events.drain('lead')) == 1
    f[-1].mark_read('worker')
    observe(tmp_path, f, READY, 1400)
    f[-1].deliver('worker', 'new')
    observe(tmp_path, f, READY, 1500)
    observe(tmp_path, f, READY, 1800)
    assert len(events.drain('lead')) == 1


def test_known_failed_notice_can_unblock_a_later_sender_without_losing_old_body(tmp_path, monkeypatch):
    panes, calls = local(monkeypatch, tmp_path, [OWNED])
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(BODY, 17.0)
        custody.finish('unknown')
    def capture(*a, **kw):
        if any(c[-1] == 'Enter' for c in keys(calls)):
            return BUSY
        typed = [c[-1] for c in keys(calls) if '-l' in c]
        if typed:
            return OWNED.replace(BODY, typed[-1])
        if any(c[-1] == 'C-u' for c in keys(calls)):
            return READY
        return OWNED
    monkeypatch.setattr(panes, 'capture', capture)
    panes.send('worker', 'Next notice')
    values = {r['text']: r['state'] for r in records(tmp_path)}
    assert values == {BODY: 'cleared', 'Next notice': 'delivered'}
    assert [c[-1] for c in keys(calls)] == ['C-e', 'C-u', 'Next notice', 'Enter']


def test_one_coordinator_wake_is_backed_by_a_retained_event(tmp_path, monkeypatch):
    from shantytown import notify
    f = fixtures(tmp_path, monkeypatch)
    wakes = []
    def wake(reg, panes, worker, detail, **kw):
        assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1
        wakes.append(worker)
        raise tmux.PaneSubmissionUnverified('coordinator queued')
    monkeypatch.setattr(notify, 'wake_recipient', wake)
    observe(tmp_path, f, IDLE_QUEUE, 1000)
    observe(tmp_path, f, IDLE_QUEUE, 1300)
    observe(tmp_path, f, IDLE_QUEUE, 1600)
    assert wakes == ['worker']
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1


def test_recovery_preserves_original_sender(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None)
    original = '[from reporter] Retained notice'
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(original, 17.0)
        custody.finish('cleared')
    sent = []
    monkeypatch.setattr(f[0], 'send', lambda pane, text: sent.append(text))
    observe(tmp_path, f, READY, 1000)
    assert sent == [original]


def test_missing_pointer_is_not_invented_acknowledgment(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch)
    observe(tmp_path, f, IDLE_QUEUE, 1000)
    for path in (tmp_path / 'inbox').glob('msg-*.json'):
        path.unlink()
    observe(tmp_path, f, IDLE_QUEUE, 1300)
    assert records(tmp_path)[0]['state'] == 'queued'
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1


def test_explicit_receipt_acknowledgment_discharges_queued_custody(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch)
    observe(tmp_path, f, QUEUED, 1000)
    f[-1].mark_read('worker')
    observe(tmp_path, f, READY, 1300)
    assert records(tmp_path)[0]['state'] == 'acknowledged'
    assert FilesEvents(tmp_path / 'events').pending('lead') == []


def test_ambiguous_pointers_never_create_a_third_or_redeliver(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state='cleared', messages=[BODY, BODY])
    monkeypatch.setattr(f[0], 'send', lambda *_: pytest.fail('ambiguous pointers'))
    observe(tmp_path, f, READY, 1000)
    observe(tmp_path, f, READY, 1300)
    assert len(f[-1].unread('worker')) == 2
    assert records(tmp_path)[0]['pointer_state'] == 'ambiguous'
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1


# aegis-185l: a stale GOVERNOR HOLD notice stranded dearing 3h and gennaro 10h,
# and the backlog watch (re-armed only on an EMPTY backlog) never paged.

def test_queued_body_restored_to_idle_composer_unblocks_the_next_sender(tmp_path, monkeypatch):
    panes, calls = local(monkeypatch, tmp_path, [OWNED])
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(BODY, 17.0)
        custody.finish('queued')
    def capture(*a, **kw):
        if any(c[-1] == 'Enter' for c in keys(calls)):
            return BUSY
        typed = [c[-1] for c in keys(calls) if '-l' in c]
        if typed:
            return OWNED.replace(BODY, typed[-1])
        if any(c[-1] == 'C-u' for c in keys(calls)):
            return READY
        return OWNED
    monkeypatch.setattr(panes, 'capture', capture)
    panes.send('worker', 'Next notice')
    values = {r['text']: r['state'] for r in records(tmp_path)}
    assert values == {BODY: 'cleared', 'Next notice': 'delivered'}
    assert [c[-1] for c in keys(calls)] == ['C-e', 'C-u', 'Next notice', 'Enter']


def test_queued_body_still_in_codex_queue_is_not_cleared(tmp_path, monkeypatch):
    panes, calls = local(monkeypatch, tmp_path, [QUEUED])
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(BODY, 17.0)
        custody.finish('queued')
    monkeypatch.setattr(panes, 'capture', lambda *a, **kw: QUEUED)
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', 'Next notice')
    assert not any(c[-1] in ('C-e', 'C-u') for c in keys(calls))
    assert {r['text']: r['state'] for r in records(tmp_path)}[BODY] == 'queued'


def test_superseded_notice_is_cleared_but_never_resent_or_pointed(tmp_path, monkeypatch):
    panes, calls = local(monkeypatch, tmp_path, [OWNED])
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(BODY, 17.0)
        custody.finish('queued')
    assert delivery.supersede(tmp_path, lambda text: text == BODY, keep='other')
    def capture(*a, **kw):
        if any(c[-1] == 'Enter' for c in keys(calls)):
            return BUSY
        typed = [c[-1] for c in keys(calls) if '-l' in c]
        if typed:
            return OWNED.replace(BODY, typed[-1])
        if any(c[-1] == 'C-u' for c in keys(calls)):
            return READY
        return OWNED
    monkeypatch.setattr(panes, 'capture', capture)
    panes.send('worker', 'Lifted notice')
    values = {r['text']: r['state'] for r in records(tmp_path)}
    assert values == {BODY: 'superseded', 'Lifted notice': 'delivered'}
    f = fixtures(tmp_path, monkeypatch, state=None)
    sent = len(keys(f[1]))
    observe(tmp_path, f, READY, 1000)
    assert f[-1].unread('worker') == []          # no pointer for superseded text
    assert len(keys(f[1])) == sent               # and nothing typed again


def test_supersede_marks_only_unfinished_stale_bodies_and_keeps_the_current_one(tmp_path):
    for text, state in [('HOLD a', 'queued'), ('HOLD b', 'unknown'), ('HOLD c', 'delivered'),
                        ('mail', 'queued'), ('HOLD now', 'queued')]:
        with delivery.Custody(tmp_path, 'worker') as custody:
            custody.begin(text, 17.0)
            custody.finish(state)
    done = delivery.supersede(tmp_path, lambda t: t.startswith('HOLD'), keep='HOLD now')
    values = {r['text']: r['state'] for r in records(tmp_path)}
    assert len(done) == 2
    assert values == {'HOLD a': 'superseded', 'HOLD b': 'superseded', 'HOLD c': 'delivered',
                      'mail': 'queued', 'HOLD now': 'queued'}
    assert delivery.supersede(tmp_path / 'absent', lambda t: True, keep='') == []


def stranded(tmp_path, monkeypatch, *, state='queued'):
    from shantytown import notify
    f = fixtures(tmp_path, monkeypatch, state=state)
    wakes = []
    monkeypatch.setattr(notify, 'wake_recipient', lambda reg, panes, worker, detail, **kw:
                        wakes.append(detail))
    return f, wakes


def stranded_events(tmp_path):
    return [e for e in FilesEvents(tmp_path / 'events').pending('lead')
            if 'unsubmitted in an idle composer' in e.detail
            or 'consecutive sends not delivered' in e.detail]


def test_owned_notice_in_idle_composer_pages_lead_after_15_minutes(tmp_path, monkeypatch):
    import time
    f, wakes = stranded(tmp_path, monkeypatch)
    t = time.time()
    observe(tmp_path, f, OWNED, t)
    observe(tmp_path, f, OWNED, t + delivery.STRANDED_SECONDS - 1)
    assert stranded_events(tmp_path) == []
    observe(tmp_path, f, OWNED, t + delivery.STRANDED_SECONDS)
    [event] = stranded_events(tmp_path)
    assert event.reason == 'delivery-stalled'
    assert BODY not in event.detail
    assert 'idle composer' in event.detail
    assert len([w for w in wakes if 'idle composer' in w]) == 1
    observe(tmp_path, f, OWNED, t + 2 * delivery.STRANDED_SECONDS)
    assert len(stranded_events(tmp_path)) == 1    # one page per episode
    # The composer empties, then the same body strands again: a new episode.
    observe(tmp_path, f, READY, t + 2 * delivery.STRANDED_SECONDS + 1)
    observe(tmp_path, f, OWNED, t + 3 * delivery.STRANDED_SECONDS)
    observe(tmp_path, f, OWNED, t + 4 * delivery.STRANDED_SECONDS)
    assert len(stranded_events(tmp_path)) == 2
    assert keys(f[1]) == []                        # the watch never types


@pytest.mark.parametrize('screen', [BUSY.replace(READY, OWNED), OWNED.replace(BODY, 'Human draft'), READY])
def test_busy_pane_foreign_draft_or_empty_composer_never_pages(tmp_path, monkeypatch, screen):
    import time
    f, wakes = stranded(tmp_path, monkeypatch, state='delivered')
    t = time.time()
    for k in range(3):
        observe(tmp_path, f, screen, t + k * delivery.STRANDED_SECONDS)
    assert stranded_events(tmp_path) == [] and wakes == []


def test_busy_mixed_backlog_pages_only_at_pending_ceiling(tmp_path, monkeypatch):
    f, wakes = stranded(tmp_path, monkeypatch, state=None)
    start = 10000
    # Interleave native queue acceptance with notices held before typing.
    with delivery.Custody(tmp_path, 'worker') as custody:
        for n in range(32):
            kind = 'bundle' if n < 22 else 'notice'
            for offset, state in enumerate(('queued', 'deferred')):
                custody.begin(f'{kind} {n} {state}', 17.0)
                custody.record['created'] = start + 84 * n + offset
                custody.finish(state)
    events = FilesEvents(tmp_path / 'events')
    for elapsed in (45 * 60, delivery.MAX_PENDING_SECONDS - 1):
        observe(tmp_path, f, BUSY, start + elapsed)
        assert events.pending('lead') == [] and wakes == []
    for extra in (0, 60):
        observe(tmp_path, f, BUSY, start + delivery.MAX_PENDING_SECONDS + extra)
    [event] = events.pending('lead')
    assert 'absolute pending ceiling' in event.detail
    assert 'queued=32 (oldest 3600s)' in event.detail
    assert 'deferred=32 (oldest 3599s)' in event.detail
    assert 'bundle' not in event.detail
    assert len(wakes) == 1 and keys(f[1]) == []
    retained = records(tmp_path)
    assert len(retained) == len(f[-1].unread('worker')) == 64
    assert all(r['state'] == r['text'].split()[-1] and not r['recovery_attempted']
               for r in retained)


def test_queue_acceptance_interrupts_failures_but_deferral_is_no_attempt(tmp_path, monkeypatch):
    f, wakes = stranded(tmp_path, monkeypatch, state=None)
    with delivery.Custody(tmp_path, 'worker') as custody:
        for n, state in enumerate(['unknown'] * 4 + ['queued', 'unknown', 'deferred']):
            custody.begin(f'notice {n}', 17.0)
            custody.record['created'] = 1000 + n
            custody.finish(state)
    observe(tmp_path, f, BUSY, 2000)
    assert wakes == []
    with delivery.Custody(tmp_path, 'worker') as custody:
        for n in range(4):
            custody.begin(f'failure {n}', 17.0)
            custody.record['created'] = 2001 + n
            custody.finish('unknown')
    observe(tmp_path, f, BUSY, 2010)
    observe(tmp_path, f, BUSY, 2020)
    [event] = stranded_events(tmp_path)
    assert '5 consecutive sends not delivered over 1005s' in event.detail
    assert len(wakes) == 1


def test_repeated_undelivered_sends_page_once_and_rearm_after_a_delivery(tmp_path, monkeypatch):
    import time
    f, wakes = stranded(tmp_path, monkeypatch, state=None)
    for n in range(delivery.FAILED_SENDS - 1):
        with delivery.Custody(tmp_path, 'worker') as custody:
            custody.begin(f'notice {n}', 17.0)
            custody.finish('unknown')
    t = time.time()  # after the sends: age is measured from the first of them
    observe(tmp_path, f, BUSY, t + delivery.STRANDED_SECONDS)
    assert stranded_events(tmp_path) == []        # four is below the threshold
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin('notice 4', 17.0)
        custody.finish('unknown')
    observe(tmp_path, f, BUSY, t + delivery.STRANDED_SECONDS)
    [event] = stranded_events(tmp_path)
    assert '5 consecutive sends not delivered' in event.detail
    observe(tmp_path, f, BUSY, t + 2 * delivery.STRANDED_SECONDS)
    assert len(stranded_events(tmp_path)) == 1
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin('delivered one', 17.0)
        custody.finish('delivered')
    observe(tmp_path, f, BUSY, t + 3 * delivery.STRANDED_SECONDS)
    assert len(stranded_events(tmp_path)) == 1    # a delivery ends the episode


def test_capture_error_while_clearing_keeps_a_superseded_body_terminal(tmp_path, monkeypatch):
    # Review of #386: failed() persists `unknown` before it captures the pane.
    # A capture that raises must not leave the old notice resubmittable.
    panes, calls = local(monkeypatch, tmp_path, [OWNED])
    with delivery.Custody(tmp_path, 'worker') as custody:
        custody.begin(BODY, 17.0)
        custody.finish('superseded')
    def capture(*a, **kw):
        raise OSError('pane unreadable')
    monkeypatch.setattr(panes, 'capture', capture)
    with delivery.Custody(tmp_path, 'worker') as custody:
        with pytest.raises(OSError):
            custody.clear_previous(panes, OWNED)
    assert {r['text']: r['state'] for r in records(tmp_path)} == {BODY: 'superseded'}
    assert keys(calls) == []


@pytest.mark.parametrize('screen', [QUEUED, BUSY])
def test_busy_codex_queue_is_pending_and_idle_queue_surfaces_after_busy(tmp_path, monkeypatch, screen):
    f, wakes = stranded(tmp_path, monkeypatch)
    for n in range(delivery.FAILED_SENDS):
        with delivery.Custody(tmp_path, 'worker') as custody:
            custody.begin(f'queued {n}', 17.0)
            custody.finish('queued')
    t = max(r['created'] for r in records(tmp_path)) + 1
    for offset in (0, 300, 900, 1800):
        observe(tmp_path, f, screen, t + offset)
    assert FilesEvents(tmp_path / 'events').pending('lead') == []
    assert wakes == [] and keys(f[1]) == []
    assert all(r['state'] == 'queued' for r in records(tmp_path))
    pointers = len(f[-1].unread('worker'))
    # A queue preview remains, but the runtime is no longer in flight.
    idle_queue = QUEUED.replace('Working (1s • esc to interrupt)\n', '')
    observe(tmp_path, f, idle_queue, t + 1801)
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1
    observe(tmp_path, f, idle_queue, t + 1801 + delivery.STALL_SECONDS - 1)
    observe(tmp_path, f, idle_queue, t + 1801 + delivery.STALL_SECONDS)
    [event] = FilesEvents(tmp_path / 'events').pending('lead')
    assert event.reason == 'delivery-stalled' and 'busy=False' in event.detail
    assert len(wakes) == 1 and len(f[-1].unread('worker')) == pointers
    assert keys(f[1]) == []


def test_busy_observation_resets_idle_grace_and_unknown_screen_is_not_idle(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None, messages=['pending'])
    for screen, now in [(READY, 1000), (BUSY, 1299), ('unreadable', 3000),
                        (READY, 4000), (READY, 4299)]:
        observe(tmp_path, f, screen, now)
        assert FilesEvents(tmp_path / 'events').pending('lead') == []
    observe(tmp_path, f, READY, 4300)
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1


@pytest.mark.parametrize('screen', [BUSY, QUEUED, 'shell or dialog', '❯ unknown draft'])
def test_absolute_backlog_ceiling_alarms_in_every_pane_state(tmp_path, monkeypatch, screen):
    f, wakes = stranded(tmp_path, monkeypatch, state=None)
    f[-1].deliver('worker', 'pending', frm='sender')
    start = 1000
    for offset in (0, 300, delivery.MAX_PENDING_SECONDS - 1):
        observe(tmp_path, f, screen, start + offset)
        assert FilesEvents(tmp_path / 'events').pending('lead') == []
    observe(tmp_path, f, screen, start + delivery.MAX_PENDING_SECONDS)
    [event] = FilesEvents(tmp_path / 'events').pending('lead')
    assert 'absolute pending ceiling' in event.detail
    assert 'box=' in event.detail and 'busy=' in event.detail
    if screen in ('shell or dialog', '❯ unknown draft'):
        assert 'observation=cannot-tell' in event.detail
    assert len(wakes) == 1 and keys(f[1]) == []
    assert len(f[-1].unread('worker')) == 1
    observe(tmp_path, f, screen, start + 89000)
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1
    assert len(wakes) == 1


# aegis-fu2: Codex can hand several queued st bodies back to the composer
# together at turn end. No single body matches, so the owned episode never arms.
JOINED = OWNED.replace(BODY, BODY + ' [from st fleet tend] QUIET-TIME HOLD LIFTED')


def occupied_events(tmp_path):
    return [e for e in FilesEvents(tmp_path / 'events').pending('lead')
            if 'matching no single st body' in e.detail]


def test_unmatched_text_in_idle_composer_with_waiting_mail_pages_once_per_episode(
        tmp_path, monkeypatch):
    import time
    f, wakes = stranded(tmp_path, monkeypatch)
    f[-1].deliver('worker', 'mail from the lead', frm='lead')
    t = time.time()
    observe(tmp_path, f, JOINED, t)
    observe(tmp_path, f, JOINED, t + delivery.STRANDED_SECONDS - 1)
    assert occupied_events(tmp_path) == []
    observe(tmp_path, f, JOINED, t + delivery.STRANDED_SECONDS)
    [event] = occupied_events(tmp_path)
    assert event.reason == 'delivery-stalled'
    assert BODY not in event.detail and 'HOLD' not in event.detail
    assert 'box=queued' in event.detail
    assert len([w for w in wakes if 'matching no single' in w]) == 1
    observe(tmp_path, f, JOINED, t + 3 * delivery.STRANDED_SECONDS)
    assert len(occupied_events(tmp_path)) == 1      # one page per episode
    assert len([w for w in wakes if 'matching no single' in w]) == 1   # and one wake
    # Seen busy, then stranded again: a new episode, paged again.
    observe(tmp_path, f, BUSY, t + 3 * delivery.STRANDED_SECONDS + 1)
    observe(tmp_path, f, JOINED, t + 4 * delivery.STRANDED_SECONDS)
    observe(tmp_path, f, JOINED, t + 5 * delivery.STRANDED_SECONDS)
    assert len(occupied_events(tmp_path)) == 2
    assert keys(f[1]) == []                          # unmatched text authorizes no key
    assert {r['state'] for r in records(tmp_path)} == {'queued'}


def test_latched_october_backlog_watch_does_not_hide_an_occupied_composer(
        tmp_path, monkeypatch):
    """The measured fleet state: watch-* alerted since 10-20, never re-armed."""
    import hashlib
    import time
    f, wakes = stranded(tmp_path, monkeypatch)
    f[-1].deliver('worker', 'mail from the lead', frm='lead')
    name = 'watch-' + hashlib.sha256(b'worker').hexdigest()
    (tmp_path / 'delivery' / (name + '.json')).write_text(json.dumps(
        dict(id=name, since=1792514093.0, alerted=True)))
    t = time.time()
    observe(tmp_path, f, JOINED, t)
    observe(tmp_path, f, JOINED, t + delivery.STRANDED_SECONDS)
    assert len(occupied_events(tmp_path)) == 1


@pytest.mark.parametrize('case', ['no-backlog', 'busy', 'owned', 'empty'])
def test_occupied_episode_needs_idle_unmatched_text_and_waiting_mail(tmp_path, monkeypatch, case):
    import time
    f, wakes = stranded(tmp_path, monkeypatch,
                        state='delivered' if case == 'no-backlog' else 'queued')
    if case != 'no-backlog':
        f[-1].deliver('worker', 'mail from the lead', frm='lead')
    screen = {'no-backlog': JOINED, 'busy': BUSY.replace(READY, JOINED),
              'owned': OWNED, 'empty': READY}[case]
    t = time.time()
    for k in range(3):
        observe(tmp_path, f, screen, t + k * delivery.STRANDED_SECONDS)
    assert occupied_events(tmp_path) == []
    assert keys(f[1]) == []


# aegis-u2s: custody ends on evidence, never on elapsed time.

@pytest.mark.parametrize('n', [1, 4])
def test_dead_session_bodies_get_one_consolidated_pointer_then_orphan(tmp_path, monkeypatch, n):
    """Dearing's #445 blocker: a restart-stranded body must still reach its owner.

    Base minted one pointer per body; 1 body -> 1 pointer, N bodies -> 1 pointer.
    """
    f = fixtures(tmp_path, monkeypatch, state=None)
    for i in range(n):
        with delivery.Custody(tmp_path, 'worker') as c:
            c.begin(f'old body {i}', 17.0)
            c.finish(('queued', 'unknown', 'cleared', 'queued')[i % 4])
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)   # agent was cycled
    monkeypatch.setattr(f[0], 'send', lambda *_: pytest.fail('dead session redelivered'))
    observe(tmp_path, f, READY, 1000)
    [pointer] = f[-1].unread('worker')
    assert f'{n} notice(s) from a previous session of worker' in pointer.body
    assert 'st agent input worker --show' in pointer.body
    recs = records(tmp_path)
    assert {r['state'] for r in recs} == {'orphaned'}
    assert {r['pointer'] for r in recs} == {pointer.id}
    observe(tmp_path, f, READY, 1100)              # a second pass mints nothing more
    assert len(f[-1].unread('worker')) == 1
    assert keys(f[1]) == []


def test_dead_session_body_with_a_pointer_or_matching_inbox_item_mints_nothing(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None, messages=['inbox body'])
    with delivery.Custody(tmp_path, 'worker') as c:
        c.begin('inbox body', 17.0)             # its own inbox item is its pointer
        c.finish('queued')
        c.begin('pointed body', 17.0)
        c.record.update(pointer='x-1', pointer_state='recorded')
        c.finish('unknown')
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)
    observe(tmp_path, f, READY, 1000)
    assert [m.body for m in f[-1].unread('worker')] == ['inbox body']
    assert {r['state'] for r in records(tmp_path)} == {'orphaned'}


def test_unreadable_inbox_never_orphans_a_pointerless_dead_body(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None)
    with delivery.Custody(tmp_path, 'worker') as c:
        c.begin('old body', 17.0)
        c.finish('queued')
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)
    monkeypatch.setattr(f[-1], 'unread', lambda *_: (_ for _ in ()).throw(OSError('board')))
    observe(tmp_path, f, READY, 1000)
    [r] = records(tmp_path)
    assert r['state'] == 'queued' and not r.get('pointer_state')


def test_unknown_pointer_write_is_never_minted_blindly_again(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state=None)
    with delivery.Custody(tmp_path, 'worker') as c:
        c.begin('old body', 17.0)
        c.finish('queued')
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)
    real = f[-1].deliver
    monkeypatch.setattr(f[-1], 'deliver', lambda *a, **k: (_ for _ in ()).throw(TimeoutError('board')))
    with pytest.raises(TimeoutError):
        observe(tmp_path, f, READY, 1000)
    [r] = records(tmp_path)
    assert r['pointer_state'] == 'attempting' and r['state'] == 'queued'
    observe(tmp_path, f, READY, 1100)              # outcome still unknown: no second write
    assert f[-1].unread('worker') == [] and records(tmp_path)[0]['state'] == 'queued'
    # The first write did land after all: its marker in unread mail resolves it.
    real('worker', records(tmp_path)[0]['receipt_marker'] + ' late', frm='st tend')
    observe(tmp_path, f, READY, 1200)
    assert records(tmp_path)[0]['state'] == 'orphaned'
    assert len(f[-1].unread('worker')) == 1


def test_current_session_and_sessionless_records_are_not_orphaned(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, state='unknown')          # session 17.0 == current
    with delivery.Custody(tmp_path, 'worker') as c:
        c.begin('no session', None)
        c.finish('unknown')
    observe(tmp_path, f, QUEUED, 1000)
    assert sorted(r['state'] for r in records(tmp_path)) == ['unknown', 'unknown']


def test_unreadable_session_identity_decides_nothing(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch)
    def boom(_):
        raise OSError('tmux gone')
    monkeypatch.setattr(f[0], 'session_created', boom)
    with pytest.raises(OSError):
        observe(tmp_path, f, READY, 1000)   # the existing recovery read also needs it
    assert {r['state'] for r in records(tmp_path)} == {'queued'}


def test_queue_drained_by_an_idle_pane_ends_custody_as_dequeued(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch)
    observe(tmp_path, f, READY, 1000)
    assert {r['state'] for r in records(tmp_path)} == {'dequeued'}
    assert keys(f[1]) == []


@pytest.mark.parametrize('screen', ['busy', 'queue-preview', 'owned', 'joined'])
def test_queued_body_still_possibly_on_screen_is_not_dequeued(tmp_path, monkeypatch, screen):
    f = fixtures(tmp_path, monkeypatch)
    s = {'busy': QUEUED, 'queue-preview': IDLE_QUEUE, 'owned': OWNED, 'joined': JOINED}[screen]
    observe(tmp_path, f, s, 1000)
    # Never ended by the drain rule; an owned body may still take the existing
    # single recovery path, which is not this rule's business.
    assert 'dequeued' not in {r['state'] for r in records(tmp_path)}


def test_latched_backlog_watch_rearms_once_only_dead_session_records_remain(tmp_path, monkeypatch):
    """The measured fleet state: watch-* alerted since 10-20, never re-armed."""
    import hashlib
    f = fixtures(tmp_path, monkeypatch, state=None)
    with delivery.Custody(tmp_path, 'worker') as c:
        c.begin('old body', 17.0)
        c.record.update(pointer='x-1', pointer_state='recorded')   # already read
        c.finish('queued')
    name = 'watch-' + hashlib.sha256(b'worker').hexdigest()
    path = tmp_path / 'delivery' / (name + '.json')
    path.write_text(json.dumps(dict(id=name, since=1792514093.0, alerted=True)))
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)
    observe(tmp_path, f, READY, 1000)
    assert not path.exists()                     # empty backlog: the episode re-arms


def test_an_unread_consolidated_pointer_keeps_the_backlog_watch_armed(tmp_path, monkeypatch):
    import hashlib
    f = fixtures(tmp_path, monkeypatch)          # pointerless queued body, session 17
    name = 'watch-' + hashlib.sha256(b'worker').hexdigest()
    path = tmp_path / 'delivery' / (name + '.json')
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)
    observe(tmp_path, f, READY, 1000)
    assert len(f[-1].unread('worker')) == 1 and path.exists()   # unread mail is backlog


def test_orphaned_records_do_not_page_consecutive_failed_sends(tmp_path, monkeypatch):
    import time
    f, wakes = stranded(tmp_path, monkeypatch, state=None)
    for n in range(delivery.FAILED_SENDS + 2):
        with delivery.Custody(tmp_path, 'worker') as c:
            c.begin(f'old notice {n}', 17.0)
            c.finish('unknown')
    monkeypatch.setattr(f[0], 'session_created', lambda _: 99.0)
    observe(tmp_path, f, BUSY, time.time() + 3 * delivery.STRANDED_SECONDS)
    assert stranded_events(tmp_path) == [] and wakes == []


def test_new_unread_pointer_keeps_latched_watch_when_queue_drains(tmp_path, monkeypatch):
    """Ending terminal custody must not rearm while its new notice is unread."""
    import hashlib
    f = fixtures(tmp_path, monkeypatch)
    name = 'watch-' + hashlib.sha256(b'worker').hexdigest()
    path = tmp_path / 'delivery' / (name + '.json')
    original = dict(id=name, since=1, alerted=True)
    path.write_text(json.dumps(original))
    observe(tmp_path, f, READY, 1000)
    assert {r['state'] for r in records(tmp_path)} == {'dequeued'}
    assert len(f[-1].unread('worker')) == 1
    assert path.exists()
    assert json.loads(path.read_text())['alerted'] is True
    observe(tmp_path, f, READY, 1100)
    assert len(f[-1].unread('worker')) == 1
    assert json.loads(path.read_text())['since'] == 1

# aegis-6wr: actual Nov8 queue chrome was invisible to the old custody reader.
MODERN_QUEUE = IDLE_QUEUE.replace('Messages to be submitted after next tool call',
                                  '• Queued follow-up inputs').replace(
    '\n' + READY, '\n    shift+← edit last queued message\n' + READY)


def test_modern_idle_queue_retains_custody_and_surfaces_on_first_tend(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, messages=[BODY])
    observe(tmp_path, f, MODERN_QUEUE, 1000)
    assert {r['state'] for r in records(tmp_path)} == {'queued'}
    [event] = FilesEvents(tmp_path / 'events').pending('lead')
    assert event.reason == 'delivery-stalled'
    assert 'idle Codex queue' in event.detail
    assert BODY not in event.detail
    assert len(f[-1].unread('worker')) == 1
    observe(tmp_path, f, MODERN_QUEUE, 1001)
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1
    assert keys(f[1]) == []


def test_modern_busy_queue_does_not_surface_as_idle(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, messages=[BODY])
    observe(tmp_path, f, 'Working (1s • esc to interrupt)\n' + MODERN_QUEUE, 1000)
    assert {r['state'] for r in records(tmp_path)} == {'queued'}
    assert FilesEvents(tmp_path / 'events').pending('lead') == []
    assert keys(f[1]) == []


def test_short_historical_queue_does_not_retain_custody_or_emit_idle_stall(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, messages=[BODY])
    screen = MODERN_QUEUE + '\nAssistant completed the earlier turn.\n' + READY
    observe(tmp_path, f, screen, 1000)
    assert {r['state'] for r in records(tmp_path)} == {'dequeued'}
    assert FilesEvents(tmp_path / 'events').pending('lead') == []
    assert len(f[-1].unread('worker')) == 1
    assert keys(f[1]) == []


def test_clipped_foreign_queue_prevents_false_dequeue_without_authorizing_keys(tmp_path, monkeypatch):
    f = fixtures(tmp_path, monkeypatch, messages=[BODY])
    screen = MODERN_QUEUE.replace(BODY, 'Some clipped foreign queue …')
    observe(tmp_path, f, screen, 1000)
    assert {r['state'] for r in records(tmp_path)} == {'queued'}
    assert len(FilesEvents(tmp_path / 'events').pending('lead')) == 1
    assert len(f[-1].unread('worker')) == 1
    assert keys(f[1]) == []


def test_busy_send_retains_body_without_typing_or_native_queue(monkeypatch, tmp_path):
    panes, calls = local(monkeypatch, tmp_path, [BUSY, BUSY])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='deferred'):
        panes.send('worker', BODY)
    assert keys(calls) == []
    [record] = records(tmp_path)
    assert record['state'] == 'deferred'
    assert record['text'] == BODY
    assert not record['recovery_attempted']


def test_deferred_body_is_sent_once_after_idle_with_durable_pointer(monkeypatch, tmp_path):
    f = fixtures(tmp_path, monkeypatch, state='deferred', messages=[BODY])
    panes, calls, card, reg, box = f
    sent = []
    monkeypatch.setattr(panes, 'send', lambda pane, body: sent.append((pane, body)))
    observe(tmp_path, f, BUSY, 1000)
    assert sent == []
    assert len(box.unread('worker')) == 1
    observe(tmp_path, f, READY, 1001)
    assert sent == [('worker', BODY)]
    assert box.unread('worker') == []
    observe(tmp_path, f, READY, 1002)
    assert sent == [('worker', BODY)]


@pytest.mark.parametrize('screen', [OWNED.replace(BODY, 'Foreign draft'), IDLE_QUEUE])
def test_deferred_recovery_does_not_submit_foreign_or_already_queued_body(monkeypatch, tmp_path, screen):
    f = fixtures(tmp_path, monkeypatch, state='deferred', messages=[BODY])
    panes = f[0]
    sent = []
    monkeypatch.setattr(panes, 'send', lambda *args: sent.append(args))
    observe(tmp_path, f, screen, 1000)
    assert sent == []
    assert len(f[-1].unread('worker')) == 1


def test_deferred_retry_requires_same_runtime_generation(monkeypatch, tmp_path):
    f = fixtures(tmp_path, monkeypatch, state='deferred', messages=[BODY])
    with delivery.Custody(tmp_path, 'worker') as custody:
        record = next(custody.records())
        record['runtime'] = 'old-runtime'
        custody.save(record)
    sent = []
    monkeypatch.setattr(f[0], 'send', lambda *args: sent.append(args))
    observe(tmp_path, f, READY, 1000)
    assert sent == []
    assert len(f[-1].unread('worker')) == 1


def test_busy_deferral_requires_persistence_before_any_key(monkeypatch, tmp_path):
    panes, calls = local(monkeypatch, tmp_path, [BUSY])
    monkeypatch.setattr(delivery.Custody, 'save', lambda *_: (_ for _ in ()).throw(OSError('full')))
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert keys(calls) == []


def test_busy_resend_of_native_queued_body_never_becomes_idle_retry(monkeypatch, tmp_path):
    panes, calls = local(monkeypatch, tmp_path, [QUEUED])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert keys(calls) == []
    assert records(tmp_path)[0]['state'] == 'queued'


def test_deferred_retry_waits_for_busy_footer_without_working_marker(monkeypatch, tmp_path):
    f = fixtures(tmp_path, monkeypatch, state='deferred', messages=[BODY])
    sent = []
    monkeypatch.setattr(f[0], 'send', lambda *args: sent.append(args))
    observe(tmp_path, f, READY + '\n  tab to queue message', 1000)
    assert sent == []
    assert not records(tmp_path)[0]['recovery_attempted']


def test_idle_retry_that_finds_busy_pane_retains_untouched_retry(monkeypatch, tmp_path):
    f = fixtures(tmp_path, monkeypatch, state='deferred', messages=[BODY])
    monkeypatch.setattr(f[0], 'capture', lambda *a, **kw: BUSY)
    observe(tmp_path, f, READY, 1000)
    assert keys(f[1]) == []
    [record] = records(tmp_path)
    assert record['state'] == 'deferred'
    assert not record['recovery_attempted']
    assert len(f[-1].unread('worker')) == 1


@pytest.mark.parametrize('state', ['deferred', 'queued', 'unknown'])
def test_changed_runtime_same_session_orphans_once_without_resend(tmp_path, monkeypatch, state):
    f = fixtures(tmp_path, monkeypatch, state=state, messages=[BODY])
    with delivery.Custody(tmp_path, 'worker') as custody:
        record = next(custody.records())
        record['runtime'] = 'previous-runtime'
        custody.save(record)
    monkeypatch.setattr(f[0], 'send', lambda *_: pytest.fail('cross-runtime resend'))
    observe(tmp_path, f, READY, 1000)
    [record] = records(tmp_path)
    assert record['state'] == 'orphaned'
    assert record['pointer'] == f[-1].unread('worker')[0].id
    observe(tmp_path, f, READY, 1001)
    assert len(f[-1].unread('worker')) == 1
    assert keys(f[1]) == []


@pytest.mark.parametrize('current', [None, '', 'raises'])
def test_unknown_runtime_does_not_end_custody(tmp_path, monkeypatch, current):
    f = fixtures(tmp_path, monkeypatch, state='unknown', messages=[BODY])
    with delivery.Custody(tmp_path, 'worker') as custody:
        record = next(custody.records())
        record['runtime'] = 'previous-runtime'
        custody.save(record)
    def runtime(_):
        if current == 'raises':
            raise OSError('runtime unreadable')
        return current
    monkeypatch.setattr(f[0], 'runtime_identity', runtime)
    with delivery.Custody(tmp_path, 'worker') as custody:
        delivery._end_custody(custody, list(custody.records()), f[0], 'worker', READY,
                              phase='orphan', readable=True)
    assert records(tmp_path)[0]['state'] == 'unknown'
    assert keys(f[1]) == []


@pytest.mark.parametrize('first', ['footer', 'idle', 'stopped'])
def test_inbox_busy_deferral_with_saved_ceiling(tmp_path, monkeypatch, capsys, first):
    from shantytown import cli, owned_work_graph, session_budget
    from shantytown.owned_work import OwnedWork
    from test_inbox_offhost_durable import crew, durable

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('TMUX_PANE', raising=False)
    monkeypatch.setenv('SHANTY_AGENT', 'sender')
    root = crew(tmp_path, sender={'role': 'administrator', 'pane': 'sender'},
                worker={'role': 'lead', 'pane': 'worker', 'reports_to': 'sender',
                        'harness': 'codex'})
    service = OwnedWork(root)
    service.stop('worker', at=100, ceiling=True)
    if first == 'stopped':
        cli.FilesStops(root / 'stopped').record('worker', at=101)
    footer = READY + '\n  tab to queue message\n'
    panes, calls = local(monkeypatch, root, [READY if first == 'idle' else footer, footer])
    monkeypatch.setattr(cli, '_panes', lambda a: panes)
    monkeypatch.setattr(panes, 'owner_state', lambda _: 'live')
    monkeypatch.setattr(panes, 'exists', lambda _: True)
    monkeypatch.setattr(session_budget, 'at_ceiling', lambda *a: SimpleNamespace(measure='items'))
    monkeypatch.setattr(owned_work_graph, 'enabled', lambda root: True)

    def unavailable(*args, **kwargs):
        raise ValueError('unavailable')

    monkeypatch.setattr('shantytown.quipu.QuipuRegistry', unavailable)
    assert durable(root, 'worker', BODY) == cli.OK
    result = capsys.readouterr()
    assert 'busy Codex delivery' in result.out
    assert records(root)[0]['state'] == 'deferred'
    assert keys(calls) == []
    assert len(FilesInbox(root / 'inbox').unread('worker')) == 1
    if first == 'stopped':
        assert 'stopped-owner: worker deliberately stopped' in result.err
        assert 'graph: UNKNOWN (ValueError)' in result.err
    else:
        assert 'stopped-owner' not in result.err


def pool_admin(root, monkeypatch, recipient='lead', *, pool=True):
    panes, calls, _, reg, box = fixtures(root, monkeypatch, state=None)
    config = '[ephemeral]\nmax_agents = 2\n' if pool else ''
    config += '[escalation]\nhuman_proxy = "admin"\n'
    if recipient:
        config += f'[notice_bundle]\nagents = ["{recipient}"]\n'
    monkeypatch.setattr(panes, 'live_agent_panes', lambda: {'lead': '%1'})
    (root / 'shantytown.toml').write_text(config)
    return panes, calls, reg.get('admin'), reg, box


def test_dead_admin_preserves_private_mail_and_pages_backup_once_across_restart(tmp_path, monkeypatch):
    from shantytown import inbox_recovery
    panes, calls, card, reg, box = pool_admin(tmp_path, monkeypatch)
    msg = box.deliver('admin', 'private original')
    events = FilesEvents(tmp_path / 'events')

    def sweep():
        inbox_recovery.sweep([card], panes, FilesInbox(tmp_path / 'inbox'),
                             root=tmp_path, reg=reg, log=pytest.fail)

    sweep()
    [original] = events.pending('admin')
    [page] = events.drain('lead')
    assert original.reason == page.reason == 'delivery-stalled'
    assert page.frm == 'admin' and 'unconfirmed' in page.detail
    assert 'private' not in page.detail and msg.id not in page.detail
    assert 'st inbox' not in page.detail and 'unread=' not in page.detail
    sweep()
    assert events.pending('lead') == [] and box.unread('admin') == [msg]
    assert events.pending('admin') == [original] and not keys(calls)
    box.mark_read('admin', ids=[msg.id])
    sweep()
    assert not events.pending('lead')
    box.deliver('admin', 'new outage')
    sweep()
    [again] = events.pending('lead')
    assert again.id != page.id


@pytest.mark.parametrize('recipient,pool', [(None, True), ('admin', True), ('worker', True),
                                        ('missing', True), ('lead', False)])
def test_no_authorized_pool_backup_keeps_original_without_self_wake(tmp_path, monkeypatch,
                                                                   recipient, pool):
    f = pool_admin(tmp_path, monkeypatch, recipient, pool=pool)
    monkeypatch.setattr(f[0], 'exists', lambda _: True)
    msg = f[-1].deliver('admin', 'private')
    observe(tmp_path, f, IDLE_QUEUE, 100)
    events = FilesEvents(tmp_path / 'events')
    assert len(events.pending('admin')) == 1
    assert not events.pending('worker') and not events.pending('lead')
    assert f[-1].unread('admin') == [msg] and not keys(f[1])


def test_busy_admin_queue_unconfirmed_until_receipt(tmp_path, monkeypatch):
    f = pool_admin(tmp_path, monkeypatch)
    with delivery.Custody(tmp_path, 'admin') as c:
        c.begin(BODY, 17.0)
        c.finish('queued')
    events = FilesEvents(tmp_path / 'events')
    observe(tmp_path, f, QUEUED, 100)
    assert not events.pending('lead')
    observe(tmp_path, f, QUEUED, 100 + delivery.MAX_PENDING_SECONDS)
    [page] = events.drain('lead')
    assert BODY not in page.detail and records(tmp_path)[0]['state'] == 'queued'
    [pointer] = f[-1].unread('admin')
    observe(tmp_path, f, IDLE_QUEUE, 4000)
    assert not events.pending('lead')
    f[-1].mark_read('admin', ids=[pointer.id])
    observe(tmp_path, f, READY, 4100)
    assert records(tmp_path)[0]['state'] == 'acknowledged'
    assert not list((tmp_path / 'delivery').glob('watch-*.json'))
    assert not events.pending('lead')


def test_confirmed_admin_delivery_never_escalates(tmp_path, monkeypatch):
    f = pool_admin(tmp_path, monkeypatch)
    with delivery.Custody(tmp_path, 'admin') as c:
        c.begin(BODY, 17.0)
        c.finish('delivered')
    observe(tmp_path, f, READY, 10000)
    assert not FilesEvents(tmp_path / 'events').pending('lead')


def test_admin_unknown_read_and_late_backup_keep_same_incident(tmp_path, monkeypatch):
    f = pool_admin(tmp_path, monkeypatch, recipient=None)
    box = f[-1]
    msg = box.deliver('admin', 'private')
    events = FilesEvents(tmp_path / 'events')
    observe(tmp_path, f, IDLE_QUEUE, 100)
    [original] = events.drain('admin')
    assert not events.pending('lead')
    with monkeypatch.context() as m:
        def unavailable(_):
            raise TimeoutError('private failure')

        m.setattr(box, 'unread', unavailable)
        (tmp_path / 'shantytown.toml').write_text(
            '[ephemeral]\nmax_agents = 2\n[escalation]\nhuman_proxy = "admin"\n'
            '[notice_bundle]\nagents = ["lead"]\n')
        observe(tmp_path, f, BUSY, 110)
        [page] = events.drain('lead')
        assert 'private' not in page.detail and page.id != original.id
    observe(tmp_path, f, IDLE_QUEUE, 120)
    assert not events.pending('lead') and not events.pending('admin')
    assert box.unread('admin') == [msg]


def test_stranded_admin_and_backlog_share_one_backup_event(tmp_path, monkeypatch):
    from shantytown.stop_event import discard_busy
    f = pool_admin(tmp_path, monkeypatch)
    f[-1].deliver('admin', 'private')
    observe(tmp_path, f, JOINED, 100)
    observe(tmp_path, f, JOINED, 100 + delivery.STRANDED_SECONDS)
    observe(tmp_path, f, BUSY, 100 + delivery.MAX_PENDING_SECONDS)
    events = FilesEvents(tmp_path / 'events')
    assert any('idle composer' in e.detail for e in events.pending('admin'))
    assert not discard_busy(events, 'lead', {'admin'})
    [page] = events.pending('lead')
    assert 'private' not in page.detail and not keys(f[1])


def test_pool_notification_order_when_administrator_is_gate_proxy(tmp_path, monkeypatch):
    from shantytown import config
    from shantytown.protocols import Agent
    f = pool_admin(tmp_path, monkeypatch, recipient=None)
    panes, calls, _, reg, box = f
    for name in ('product', 'ops', 'reserve'):
        reg.set(Agent(name, role='lead', pane=name, reports_to='admin'))
    path = tmp_path / 'shantytown.toml'
    path.write_text(path.read_text() + '[notice_bundle]\n'
                    'agents = ["admin", "product", "ops", "reserve"]\n')
    live = {'admin', 'lead', 'product', 'ops', 'reserve'}
    monkeypatch.setattr(panes, 'live_agent_panes', lambda: {p: p for p in live})
    msg = box.deliver('admin', 'private original')
    events = FilesEvents(tmp_path / 'events')
    observe(tmp_path, f, IDLE_QUEUE, 100)
    [page] = events.pending('product')
    assert 'private' not in page.detail and msg.id not in page.detail
    live.remove('product')
    observe(tmp_path, f, IDLE_QUEUE, 101)
    assert not events.pending('product')
    assert events.deliver_once(page, lambda: pytest.fail('stale recipient')) is False
    live.add('product')
    observe(tmp_path, f, IDLE_QUEUE, 102)
    [moved] = events.drain('ops')
    assert moved.id == page.id and moved.ts == page.ts
    live.remove('ops')
    observe(tmp_path, f, IDLE_QUEUE, 103)
    assert not any(events.pending(name) for name in live - {'admin'})
    assert len(events.pending('admin')) == 1 and not keys(calls)
    assert box.unread('admin') == [msg]
    assert config.load_or_default(tmp_path)[0].escalation_human_proxy == 'admin'


def test_pool_backup_pending_through_outage_and_no_return_loop(tmp_path, monkeypatch):
    from shantytown.protocols import Agent
    f = pool_admin(tmp_path, monkeypatch, recipient=None)
    panes, calls, _, reg, box = f
    reg.set(Agent('other', role='lead', pane='other'))
    path = tmp_path / 'shantytown.toml'
    path.write_text(path.read_text() + '[notice_bundle]\n'
                    'agents = ["missing", "lead", "lead", "other"]\n')
    live = set()
    monkeypatch.setattr(panes, 'live_agent_panes', lambda: {p: p for p in live})
    msg = box.deliver('admin', 'private')
    events = FilesEvents(tmp_path / 'events')
    observe(tmp_path, f, IDLE_QUEUE, 100)
    assert not events.pending('lead') and not events.pending('other')
    live.add('lead')
    observe(tmp_path, f, BUSY, 101)
    [page] = events.pending('lead')
    live.clear()
    observe(tmp_path, f, BUSY, 102)
    assert events.pending('lead') == [page]
    live.add('other')
    observe(tmp_path, f, BUSY, 103)
    live.clear()
    live.add('lead')
    observe(tmp_path, f, BUSY, 104)
    assert not events.pending('lead')
    [pending] = events.pending('other')
    assert pending.id == page.id
    assert box.unread('admin') == [msg] and not keys(calls)


@pytest.mark.parametrize('invalid', ['ambiguous', 'retired', 'remote', 'shared', 'alias'])
def test_pool_backup_rejects_unsafe_route(tmp_path, monkeypatch, invalid):
    from shantytown.protocols import Agent
    f = pool_admin(tmp_path, monkeypatch)
    panes, calls, _, reg, box = f
    if invalid == 'ambiguous':
        reg.set(Agent('second', role='administrator', pane='second'))
    elif invalid == 'shared':
        reg.set(Agent('second', pane='lead'))
    else:
        reg.set(Agent('lead', role='lead', pane='lead', retired=invalid == 'retired',
                      host='elsewhere' if invalid == 'remote' else None))
    if invalid == 'alias':
        monkeypatch.setattr(panes, 'live_agent_panes', lambda: {'admin': '%1', 'lead': '%1'})
    msg = box.deliver('admin', 'private')
    observe(tmp_path, f, IDLE_QUEUE, 100)
    assert not FilesEvents(tmp_path / 'events').pending('lead')
    assert box.unread('admin') == [msg] and not keys(calls)


def test_live_agent_panes_excludes_dead_shell_and_ambiguous_sessions(monkeypatch):
    result = SimpleNamespace(returncode=0, stdout=(
        '%1\tone\t0\tcodex\n%2\ttwo\t1\tclaude\n%3\tthree\t0\tbash\n'
        '%4\tmany\t0\tnode\n%5\tmany\t0\tclaude\n'))
    monkeypatch.setattr(tmux.subprocess, 'run', lambda *a, **kw: result)
    assert tmux.Tmux().live_agent_panes() == {
        '%1': '%1', 'one': '%1', '%4': '%4', '%5': '%5'}
    result.returncode = 1
    assert tmux.Tmux().live_agent_panes() == {}


@pytest.mark.parametrize('interrupted', [False, True])
def test_startup_without_inbox_pages_live_lead_after_restart(tmp_path, monkeypatch, interrupted):
    from shantytown import cli, ephemeral as eph, inbox_recovery, notice_bundle, startup_alert
    from test_startup_alert import states

    panes, calls, card, reg, box = pool_admin(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, '_registry', lambda _: reg)
    routes = cli._spawn_result_route(SimpleNamespace(root=tmp_path), panes)
    ticket = dict(id='q-000000000001', job='task', item='it-1', administrator='admin')
    with eph.lock(tmp_path):
        eph.enqueue(tmp_path, ticket)
        eph.drop(tmp_path, ticket['id'], 'nothing typed: private', 10, refused=True)

    def crash(*_):
        raise SystemExit

    if interrupted:
        with pytest.raises(SystemExit):
            startup_alert.flush(tmp_path, crash)
    else:
        startup_alert.flush(tmp_path, routes[2])
    assert not list(startup_alert.directory(tmp_path).glob('*.json'))
    assert states(tmp_path) == ['UNKNOWN' if interrupted else 'pending']
    assert not box.unread('admin') and not keys(calls)
    events = FilesEvents(tmp_path / 'events')
    incident, = events.pending('admin')
    assert incident.reason == 'ephemeral-startup-failed'

    def restart():
        inbox_recovery.sweep([card], panes, FilesInbox(tmp_path / 'inbox'),
                             root=tmp_path, reg=reg, log=pytest.fail)

    restart()
    page, = events.drain('lead')
    assert page.reason == 'delivery-stalled' and page.frm == 'admin'
    assert 'it-1' not in page.detail and 'private' not in page.detail
    restart()
    assert not events.pending('lead') and incident in events.pending('admin')
    monkeypatch.setattr(notice_bundle.time, 'time', lambda: incident.ts + 180)
    wakes = []
    notice_bundle.sweep(tmp_path, notice_bundle.Policy(),
                        (None, None, lambda to, text: wakes.append(to) or True))
    assert wakes == ([] if interrupted else ['admin'])
    assert states(tmp_path) == ['UNKNOWN' if interrupted else 'sent']
    assert startup_alert.unresolved(tmp_path, 'admin') is interrupted
    events.drain('admin')
    assert not startup_alert.unresolved(tmp_path, 'admin')


@pytest.mark.parametrize("queued,interrupted", [(False, False), (True, False), (False, True)])
def test_launch_diagnostics_stay_out_of_administrator_status(tmp_path, monkeypatch, queued, interrupted):
    from contextlib import closing
    from shantytown import ephemeral as eph, lost_starts, notice_bundle, startup_alert, stop_event
    from test_ephemeral import _rec
    from test_lost_starts import board, job

    root = tmp_path
    panes, _, card, reg, box = pool_admin(root, monkeypatch)
    events = FilesEvents(root / "events")
    now = delivery.time.time()
    board(root, {"id": "it-1"}, {"id": "it-2"}, at=now)
    sentinel = "fixture-only"
    reason = f"malformed {sentinel}\nmore details"
    wakes = []

    def wake(to, text):
        assert to == "admin"
        wakes.append(text)
        return None  # Unconfirmed delivery must produce a safe reminder.

    if queued:
        ticket = dict(id="q-000000000001", job="task", item="it-1", administrator="admin")
        with eph.lock(root):
            eph.enqueue(root, ticket)
            eph.drop(root, ticket["id"], reason, now, refused=True)
        startup_alert.flush(root, wake)
        assert json.loads(eph.kept_path(root, ticket["id"]).read_text())["reason"] == reason
    else:
        rec = _rec(root, administrator="admin", spawned_by="admin", state=eph.LAUNCHING, now=now)
        write = eph._write_record

        def fail_pending(root, path, data):
            if path.parent == startup_alert.directory(root):
                raise OSError(sentinel)
            write(root, path, data)

        with monkeypatch.context() as patch:
            if interrupted:
                patch.setattr(eph, "_write_record", fail_pending)
            eph.finish(root, rec["name"], "failed", reason, "launch failed", now=now,
                       persist_event=events.persist, comment=lambda *_: None,
                       schedule_teardown=lambda _: None, wake=wake)
        saved = eph.read(root, rec["name"])
        assert reason in saved["result"]["summary"]
        # Simulate teardown without starting a process or touching a checkout.
        eph.write(root, dict(saved, state=eph.DONE))
        if interrupted:
            assert not events.pending("admin") and not wakes
            assert saved["startup_retry"] is True
            from shantytown import ephemeral_archive
            assert ephemeral_archive.keep_reason(root, eph.read(root, rec["name"]),
                                                 now + ephemeral_archive.ARCHIVE_AFTER_S + 1) == "startup incident pending"
            for _ in range(2):
                startup_alert.retry_jobs(root)
                startup_alert.flush(root, wake)
            assert "startup_retry" not in eph.read(root, rec["name"])

    pending = events.pending("admin")
    stop = stop_event._compose_reason(pending, {}, now=now)
    assert sentinel not in stop and "it-1" in stop
    incident, = pending
    assert incident.reason == "ephemeral-startup-failed"
    assert len(wakes) == 1 and incident.detail in wakes[0] and sentinel not in wakes[0]
    delivery.observe_administrator(root, reg, card, panes, box, down=True)
    page, = events.pending("lead")
    assert page.reason == "delivery-stalled" and sentinel not in page.detail
    with closing(notice_bundle.connect(root)) as db:
        _, reminders = notice_bundle.reminders(db, "admin", now + 180, turn=True)
        reminder, = reminders.values()
        assert incident.detail in reminder and sentinel not in reminder

    row, = lost_starts.refresh(root, now=now)["lost"]
    status, _ = lost_starts.at_stop(root, "admin", administrator=True, now=now)
    assert "it-1  LOST START" in status and sentinel not in status
    assert sentinel not in lost_starts.line(row, now)
    job(root, item="it-2", name="eph-task-abc002", spawned=now + 1)
    assert [r["item"] for r in lost_starts.evaluate(root, now=now + 2)["lost"]] == ["it-1"]
    job(root, item="it-1", name="eph-task-abc001", spawned=now + 3)
    assert not lost_starts.evaluate(root, now=now + 4)["lost"]
    assert incident in events.pending("admin")
