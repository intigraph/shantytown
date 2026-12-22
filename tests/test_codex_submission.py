"""Submission evidence must be stronger than a successful send-keys call."""
import hashlib
import subprocess

import pytest

from shantytown import tmux, triage

FOOTER = '  gpt-6 high · /workspace'
READY = '\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n' + FOOTER
BUSY = 'Working (1s • esc to interrupt)\n' + READY
BODY = 'Delivery control: continue the assigned work.'
OWNED = '\x1b[1m›\x1b[0m ' + BODY + '\n\n' + FOOTER
QUEUED = ('Working (1s • esc to interrupt)\n'
          'Messages to be submitted after next tool call\n  ↳ ' + BODY + '\n' + READY)


def transport(monkeypatch, frames, foreground='codex', typed_frame=None):
    panes = tmux.Tmux()
    calls = []
    initial = frames[0]
    frames = iter(frames)
    last = ['']
    fresh_typed = [False]

    def capture(_pane, **_kw):
        if not fresh_typed[0] and any('send-keys' in c and '-l' in c for c in calls):
            # A list models a composer repainted over several frames: each
            # capture after typing takes the next one (aegis-4kdx).
            if isinstance(typed_frame, list):
                current = typed_frame.pop(0)
                fresh_typed[0] = not typed_frame
            else:
                fresh_typed[0] = True
                current = typed_frame if typed_frame is not None else (
                    ('Working (1s • esc to interrupt)\n' if triage.mid_flight(initial) else '') + OWNED)
            if isinstance(current, Exception):
                raise current
            return current
        last[0] = next(frames, last[0])
        if isinstance(last[0], Exception):
            raise last[0]
        return last[0]

    monkeypatch.setattr(panes, 'capture', capture)
    monkeypatch.setattr(panes, 'foreground', lambda _: foreground)
    monkeypatch.setattr(tmux, '_journal_send', lambda *_: None)
    monkeypatch.setattr(tmux, '_CODEX_POLLS', 2)
    monkeypatch.setattr(tmux, '_CODEX_ATTEMPTS', 2)
    monkeypatch.setattr(tmux.time, 'sleep', lambda seconds: calls.append(('sleep', seconds)))
    monkeypatch.setattr(tmux.subprocess, 'run', lambda args, **kw: calls.append(args))
    return panes, calls


def keys(calls):
    # Logical body/submit operations; framing is asserted separately by the
    # launch transport tests against the raw command stream.
    return [c for c in calls if 'send-keys' in c and c[-7:] not in (
        ['-H', '1b', '5b', '32', '30', '30', '7e'],
        ['-H', '1b', '5b', '32', '30', '31', '7e'])]


def test_queue_footer_is_busy_for_crew_even_without_spinner():
    assert triage.work_state(READY, True) == triage.IDLE
    assert triage.work_state(READY + '\n  tab to queue message', True) == triage.BUSY


def test_live_turn_is_observed_after_a_separate_settle(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, BUSY])
    panes.send('worker', BODY)
    first_enter = next(i for i, c in enumerate(calls) if c[-1] == 'Enter')
    assert ('sleep', tmux._CODEX_SETTLE_S) in calls[:first_enter]
    assert len(keys(calls)) == 2


def test_one_enter_retry_recovers_only_our_pending_body(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, OWNED, OWNED, OWNED, BUSY])
    panes.send('worker', BODY)
    sends = keys(calls)
    assert [c[-1] for c in sends if '-l' not in c] == ['Enter', 'Enter']
    assert [c[-1] for c in sends if '-l' in c] == [BODY]


@pytest.mark.parametrize('retry_foreground', [None, 'bash', 'claude', 'unrecognized', 'node'])
def test_retry_requires_positive_codex_identity(monkeypatch, retry_foreground):
    panes, calls = transport(monkeypatch, [READY, OWNED, OWNED, OWNED, BUSY])
    foregrounds = iter(['codex', 'codex', retry_foreground])
    monkeypatch.setattr(panes, 'foreground', lambda _: next(foregrounds))
    monkeypatch.setattr(panes, 'cmdline', lambda _: None)
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1


def test_retry_accepts_node_only_with_live_codex_identity(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, OWNED, OWNED, OWNED, BUSY])
    foregrounds = iter(['codex', 'codex', 'node'])
    monkeypatch.setattr(panes, 'foreground', lambda _: next(foregrounds))
    monkeypatch.setattr(panes, 'cmdline', lambda _: 'CODEX_HOME=/tmp/probe node /opt/codex')
    panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 2


def test_persistent_stranding_is_unverified_and_never_resends_the_body(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, OWNED])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='UNVERIFIED'):
        panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 2
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


def test_someone_elses_input_never_gets_a_retry_enter(monkeypatch):
    foreign = OWNED.replace(BODY, 'Unrelated operator input')
    panes, calls = transport(monkeypatch, [READY, foreign])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1


def test_existing_foreign_input_is_not_appended_to_or_submitted(monkeypatch):
    panes, calls = transport(monkeypatch, [OWNED.replace(BODY, "Operator input")])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='nothing added'):
        panes.send('worker', BODY)
    assert keys(calls) == []


def test_refused_send_into_occupied_composer_is_journaled(monkeypatch):
    # aegis-9t4: a stranded body silently refused every later sender for an hour.
    panes, calls = transport(monkeypatch, [OWNED.replace(BODY, "Operator input")])
    journal = []
    monkeypatch.setattr(tmux, '_journal_send', lambda pane, text: journal.append((pane, text)))
    with pytest.raises(tmux.PaneSubmissionUnverified, match='nothing added'):
        panes.send('worker', BODY)
    assert keys(calls) == []
    assert journal == [('worker', '<refused:occupied-composer:' + BODY + '>')]


def test_clipped_composer_is_not_treated_as_empty(monkeypatch):
    clipped = '\n'.join(['typed text wrapped beyond the prompt'] * 20) + '\n' + FOOTER
    panes, calls = transport(monkeypatch, [clipped])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='nothing added'):
        panes.send('worker', BODY)
    assert keys(calls) == []


def test_busy_crew_activity_alone_does_not_prove_delivery(monkeypatch):
    panes, calls = transport(monkeypatch, [BUSY, BUSY])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']


def test_busy_activity_does_not_hide_our_typed_body(monkeypatch):
    busy_owned = 'Working (1s • esc to interrupt)\n' + OWNED
    panes, calls = transport(monkeypatch, [BUSY, busy_owned])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


def test_observed_queue_with_our_preview_is_not_delivery(monkeypatch):
    panes, _ = transport(monkeypatch, [BUSY, QUEUED])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)


def test_fresh_startup_queue_can_drain_into_observed_turn(monkeypatch):
    startup_queue = '• Queued follow-up inputs\n  ↳ ' + BODY + '\n' + READY
    panes, calls = transport(monkeypatch, [READY] + [startup_queue] * 4 + [BUSY])
    panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls)] == [BODY, 'Enter']


def test_persistent_startup_queue_waits_without_resubmitting(monkeypatch):
    startup_queue = '• Queued follow-up inputs\n  ↳ ' + BODY + '\n' + READY
    panes, calls = transport(monkeypatch, [READY, startup_queue])
    monkeypatch.setattr(tmux, '_CODEX_OBSERVE_POLLS', 3)
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert calls.count(('sleep', tmux._CODEX_POLL_S)) == 5
    assert [c[-1] for c in keys(calls)] == [BODY, 'Enter']


def test_startup_queue_observation_respects_caller_deadline(monkeypatch):
    startup_queue = '• Queued follow-up inputs\n  ↳ ' + BODY + '\n' + READY
    panes, calls = transport(monkeypatch, [startup_queue])
    clock = [0.0]
    monkeypatch.setattr(tmux.time, 'monotonic', lambda: clock[0])

    def sleep(seconds):
        clock[0] += seconds
        calls.append(('sleep', seconds))

    monkeypatch.setattr(tmux.time, 'sleep', sleep)
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes._verify_codex_submission('worker', BODY, READY, deadline=0.3)
    assert clock[0] == 0.3
    assert keys(calls) == []


@pytest.mark.parametrize('proof_kind', ['exact', 'missing', 'other-body', 'other-pane'])
def test_busy_bootstrap_requires_exact_native_body_proof(monkeypatch, proof_kind):
    panes, calls = transport(monkeypatch, [BUSY, BUSY])
    proof = None
    if proof_kind != 'missing':
        proof = tmux.SubmissionObserved(
            'other' if proof_kind == 'other-pane' else 'worker',
            hashlib.sha256(
                ('other' if proof_kind == 'other-body' else BODY).encode()).hexdigest())
    monkeypatch.setattr(panes, '_codex_native_probe', lambda *a: lambda: proof)
    if proof_kind == 'exact':
        panes.send('worker', BODY)
    else:
        with pytest.raises(tmux.PaneSubmissionUnverified):
            panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


def test_other_queue_message_is_not_our_receipt(monkeypatch):
    panes, _ = transport(monkeypatch, [BUSY, QUEUED.replace(BODY, 'Another message')])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)


def test_a_preexisting_queue_preview_is_not_a_new_receipt(monkeypatch):
    panes, _ = transport(monkeypatch, [QUEUED, QUEUED])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)


def test_node_hosted_codex_is_identified_from_its_live_settings(monkeypatch):
    panes, _ = transport(monkeypatch, [READY, BUSY], foreground='node')
    monkeypatch.setattr(panes, 'cmdline', lambda _: 'CODEX_HOME=/tmp/probe node /opt/codex')
    panes.send('worker', BODY)


def test_capture_timeout_is_unverified_without_enter_retry(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, subprocess.TimeoutExpired('tmux', 2)])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1


def test_launcher_and_other_harnesses_keep_their_transport(monkeypatch):
    panes, calls = transport(monkeypatch, [READY], foreground='claude')
    panes.send('worker', BODY)
    assert not any(c == ('sleep', tmux._CODEX_SETTLE_S) for c in calls)
    assert len(keys(calls)) == 2


def test_ghost_and_partial_input_cannot_authorize_enter():
    assert not tmux._codex_owned_input(READY, 'Ask Codex to do anything')
    assert not tmux._codex_owned_input(OWNED.replace(BODY, BODY[:10]), BODY)
    assert tmux._codex_owned_input(OWNED, BODY)
    assert not tmux._codex_owned_input(OWNED.replace('assigned work', 'assignedwork'), BODY)


def test_explicit_resend_submits_exact_stranded_body_without_retyping(monkeypatch):
    panes, calls = transport(monkeypatch, [OWNED, OWNED, OWNED, OWNED, BUSY])
    panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls)] == ['Enter']


def test_resend_of_exact_body_waits_for_hook_to_finish(monkeypatch):
    busy_owned = 'Working (1s • esc to interrupt)\n' + OWNED
    panes, calls = transport(monkeypatch, [busy_owned, busy_owned, busy_owned, OWNED, BUSY])
    panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls)] == ['Enter']


def test_busy_owned_input_queues_once_without_retyping(monkeypatch):
    busy_owned = 'Working (1s • esc to interrupt)\n' + OWNED
    panes, calls = transport(monkeypatch, [busy_owned, busy_owned, busy_owned,
                                          busy_owned, QUEUED])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls)] == ['Tab']


def test_current_footer_and_single_word_model_are_owned():
    footer = '  GPT-6.1-Sol default · ~/workspace · Current task\n  ? for shortcuts'
    assert tmux._codex_owned_input(OWNED.replace(FOOTER, footer), BODY)
    assert tmux._codex_owned_input(OWNED.replace(FOOTER, '  gpt-6 · /workspace'), BODY)


def test_footer_like_foreign_suffix_never_authorizes_submission():
    screen = OWNED.replace('\n\n' + FOOTER,
                           '\n  gpt-6 high · /fake\nforeign input\n' + FOOTER)
    assert not tmux._codex_owned_input(screen, BODY)


def test_recovery_never_types_after_composer_changes(monkeypatch):
    panes, calls = transport(monkeypatch, [OWNED.replace(BODY, 'Operator input')])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.submit_owned('worker', BODY)
    assert keys(calls) == []


def test_busy_foreign_composer_never_queues(monkeypatch):
    busy_foreign = 'Working (1s • esc to interrupt)\n' + OWNED.replace(BODY, 'Operator input')
    panes, calls = transport(monkeypatch, [busy_foreign])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert keys(calls) == []


def test_slow_hook_gets_rechecked_until_submission_without_retyping(monkeypatch):
    panes, calls = transport(monkeypatch, [READY] + [OWNED] * 7 + [BUSY])
    monkeypatch.setattr(tmux, '_CODEX_ATTEMPTS', 4)
    panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 3


def test_initial_busy_send_queues_even_when_UI_wraps_inside_a_word(monkeypatch):
    # Real 8mcb shape: Codex paints wrapped paths as separate terminal rows.
    # Exact ownership correctly refuses that rendering, so waiting for a retry
    # ownership match cannot be the first mechanism that selects the queue key.
    wrapped = 'Working (3h • esc to interrupt)\n' + OWNED.replace('assigned', 'assi\n  gned')
    assert not tmux._codex_owned_input(wrapped, BODY)
    panes, calls = transport(monkeypatch, [BUSY, QUEUED], typed_frame=wrapped)
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


def test_initial_key_uses_fresh_busy_state_not_the_pretyping_state(monkeypatch):
    busy_owned = 'Working (1s • esc to interrupt)\n' + OWNED
    panes, calls = transport(monkeypatch, [READY, QUEUED], typed_frame=busy_owned)
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']


def test_finished_old_turn_gets_enter_and_new_turn_can_be_observed(monkeypatch):
    panes, calls = transport(monkeypatch, [BUSY, BUSY], typed_frame=OWNED)
    assert panes.send('worker', BODY).pane == 'worker'
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Enter']


def test_busy_composer_repainted_late_is_still_queued_not_stranded(monkeypatch):
    # aegis-4kdx: a mid-turn Codex pane repainted the typed body after the
    # first 0.5s sample. One early frame used to raise with NO key sent,
    # leaving the relay TYPED in the composer and blocking later sends.
    busy_unpainted = 'Working (1s • esc to interrupt)\n' + READY
    busy_owned = 'Working (1s • esc to interrupt)\n' + OWNED
    panes, calls = transport(monkeypatch, [BUSY, QUEUED],
                             typed_frame=[busy_unpainted, busy_unpainted, busy_owned])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]
    assert calls.count(('sleep', tmux._CODEX_TYPED_POLL_S)) >= 2


def test_composer_never_showing_the_body_still_withholds_every_key(monkeypatch):
    busy_unpainted = 'Working (1s • esc to interrupt)\n' + READY
    panes, calls = transport(monkeypatch, [BUSY], typed_frame=[busy_unpainted] * 3)
    with pytest.raises(tmux.PaneSubmissionUnverified, match='not observed'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == []
    assert calls.count(('sleep', tmux._CODEX_TYPED_POLL_S)) == tmux._CODEX_TYPED_POLLS - 1


@pytest.mark.parametrize('frame', [READY, 'unreadable frame', subprocess.TimeoutExpired('tmux', 2)])
def test_unreadable_or_untyped_initial_frame_withholds_submission(monkeypatch, frame):
    panes, calls = transport(monkeypatch, [READY], typed_frame=frame)
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == []
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


@pytest.mark.parametrize('foreground', [None, 'bash', 'claude', 'unrecognized'])
def test_initial_submission_rechecks_positive_codex_identity(monkeypatch, foreground):
    panes, calls = transport(monkeypatch, [READY])
    observed = iter(['codex', foreground])
    monkeypatch.setattr(panes, 'foreground', lambda _: next(observed))
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == []


@pytest.mark.parametrize('heading', ['Messages to be submitted after next tool call',
                                    '• Queued follow-up inputs'])
def test_queue_reader_matches_later_previews(heading):
    screen = heading + '\n  ↳ Other message\n  ↳ ' + BODY + '\n' + READY
    assert tmux._codex_queued(screen, BODY)
    assert not tmux._codex_queued(screen, 'Unrelated receipt')


def test_quoted_queue_in_transcript_is_not_current_queue():
    transcript = '• Queued follow-up inputs\n  ↳ ' + BODY + '\n' + READY
    assert not tmux._codex_queue(transcript + '\nAssistant reply\n' * 45 + READY)
    assert not tmux._codex_queue(READY + '\nDiscuss Queued follow-up inputs ↳ ' + BODY)


@pytest.mark.parametrize('heading', ['Messages to be submitted after next tool call',
                                    '• Queued follow-up inputs'])
def test_short_historical_queue_ends_at_previous_composer(heading):
    historical = heading + '\n  ↳ ' + BODY + '\n' + READY
    screen = historical + '\nAssistant completed the earlier turn.\n' + READY
    assert not tmux._codex_queue(screen)
    assert not tmux._codex_queued(screen, BODY)
    current = heading + '\n  ↳ Current pending receipt\n' + READY
    assert tmux._codex_queued(historical + '\nReply\n' + current,
                              'Current pending receipt')
    assert not tmux._codex_queued(historical + '\nReply\n' + current, BODY)


def test_modern_busy_queue_never_claims_delivery(monkeypatch):
    modern = QUEUED.replace('Messages to be submitted after next tool call',
                            '• Queued follow-up inputs')
    panes, calls = transport(monkeypatch, [BUSY, modern])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']


def test_busy_footer_queues_when_working_marker_is_offscreen(monkeypatch):
    typed = OWNED + '\n  tab to queue message\n'
    panes, calls = transport(monkeypatch, [BUSY, QUEUED], typed_frame=typed)
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Tab']


def test_quoted_queue_hint_in_body_does_not_select_tab(monkeypatch):
    typed = OWNED.replace(BODY, BODY + '\n  tab to queue message')
    panes, calls = transport(monkeypatch, [READY, BUSY], typed_frame=typed)
    panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Enter']


@pytest.mark.parametrize('screen', [
    OWNED + '\n  tab to queue message\n' + READY,
    OWNED.replace(FOOTER, '') + '\n  tab to queue message',
    FOOTER + '\n  tab to queue message',
])
def test_queue_hint_requires_current_composer_and_footer_suffix(screen):
    assert not tmux._codex_submission_busy(screen)


def test_retry_uses_busy_footer_without_retyping(monkeypatch):
    pending = OWNED + '\n  tab to queue message\n'
    panes, calls = transport(monkeypatch, [READY, pending, pending, pending, QUEUED])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='queued'):
        panes.send('worker', BODY)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Enter', 'Tab']
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


def test_taken_body_with_late_turn_start_is_observed_without_a_second_key(monkeypatch):
    # aegis-cxy: a fresh Codex job empties the composer at Enter but shows its
    # Working row only seconds later (MCP boot). That is a delivery, not UNVERIFIED.
    panes, calls = transport(monkeypatch, [READY, READY, READY, READY, READY, READY, BUSY])
    panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1
    assert [c[-1] for c in keys(calls) if '-l' in c] == [BODY]


def test_taken_body_that_never_starts_a_turn_is_still_unverified_and_not_resent(monkeypatch):
    monkeypatch.setattr(tmux, '_CODEX_OBSERVE_POLLS', 5)
    panes, calls = transport(monkeypatch, [READY, READY])
    with pytest.raises(tmux.PaneSubmissionUnverified, match='not observed'):
        panes.send('worker', BODY)
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1
    # It watched the whole bounded window before saying so.
    assert sum(1 for c in calls if c == ('sleep', tmux._CODEX_POLL_S)) >= 2 + 5
