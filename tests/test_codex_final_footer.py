"""Synthetic Codex composer with a lone model/path footer."""
import pytest

from shantytown import input_observation, tmux, triage
from tests.test_codex_submission import BUSY, OWNED, READY, keys, transport

PROMPT = '\x1b[1m›\x1b[0m '
BODY = 'first\n\n  second\n  third\n  fourth\n\n  last'
FOOTER = '  \x1b[38;2;12;34;56mGPT-6 default\x1b[39m · ~/project'
SCREEN = PROMPT + BODY + '\n\n' + FOOTER + '\n\n'


def test_wrapped_input_is_visible_but_not_owned():
    result = input_observation.classify(SCREEN, started_at=1, observed_at=2, elapsed_seconds=1)
    assert (result['state'], result['reason']) == (triage.INPUT_QUEUED, 'typed-composer')
    assert triage.input_evidence(SCREEN) == PROMPT + BODY
    assert triage.work_state(SCREEN, True) == triage.QUEUED
    assert not tmux._codex_owned_input(SCREEN, BODY)


@pytest.mark.parametrize('screen', [
    triage.strip_attrs(SCREEN),
    SCREEN.replace(PROMPT, '› '),
    SCREEN.replace(PROMPT, ''),
    SCREEN.replace('first', ''),
    SCREEN.replace(PROMPT, '\x1b[1;2m› '),
    SCREEN.replace('first', '\x1b[2msuggestion\x1b[0m'),
    SCREEN.replace(FOOTER, triage.strip_attrs(FOOTER)),
    SCREEN.replace(FOOTER, '\x1b[0mGPT-6 default · ~/project'),
    SCREEN.replace('~/project', 'ordinary output'),
    SCREEN.replace('~/project', '~/project extra output'),
    SCREEN.replace('second', FOOTER),
    SCREEN.replace('third', '─' * 40),
    SCREEN.replace('first', 'first\nold output'),
    SCREEN + 'more output',
])
def test_weak_or_stale_evidence_cannot_authorize_typing(monkeypatch, screen):
    assert triage.input_state(screen) in (triage.INPUT_UNKNOWN, triage.INPUT_ABSENT)
    panes, calls = transport(monkeypatch, [screen])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', 'new text')
    assert not keys(calls)


def test_mixed_text_with_dim_footer_still_blocks_typing():
    screen = SCREEN.replace('first', 'typed\x1b[2m suggestion\x1b[0m')
    screen = screen.replace(FOOTER, '\x1b[2mGPT-6 default · /workspace\x1b[0m')
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert triage.input_evidence(screen).endswith('last')


def test_matching_observation_cannot_authorize_resend(monkeypatch):
    panes, calls = transport(monkeypatch, [SCREEN])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert not keys(calls)


def test_observation_after_paste_cannot_authorize_initial_key(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, SCREEN], typed_frame=SCREEN)
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', BODY)
    assert not [c for c in keys(calls) if '-l' not in c]


def test_transient_typed_paste_cannot_submit_observation(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, SCREEN], typed_frame=[OWNED, SCREEN])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', 'x' * 513)
    assert any('-l' in c for c in keys(calls))
    assert not [c for c in keys(calls) if '-l' not in c]


def test_settled_long_paste_can_submit(monkeypatch):
    body = 'x' * 513
    typed = PROMPT + body
    panes, calls = transport(monkeypatch, [READY, BUSY],
                             typed_frame=[typed] * (1 + tmux._CODEX_LAUNCH_STABLE_POLLS))
    panes.send('worker', body)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Enter']


@pytest.mark.parametrize('strip', [False, True])
def test_continuation_prompt_cannot_authorize_keys(monkeypatch, strip):
    screen = SCREEN.replace('  last', '  ›')
    if strip:
        screen = triage.strip_attrs(screen)
    panes, calls = transport(monkeypatch, [screen])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', 'new text')
    assert not [c for c in calls if 'send-keys' in c]
    assert triage.input_state(screen) == triage.INPUT_UNKNOWN
    assert triage.input_state(screen, for_submission=True) == triage.INPUT_UNKNOWN
