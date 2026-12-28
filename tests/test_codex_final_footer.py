"""Synthetic Codex composer with a lone model/path footer."""
import pytest

from tests.test_codex_input_box import Panes
from shantytown import input_box, input_observation, tmux, triage
from tests.test_codex_submission import BODY as SUBMITTED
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


@pytest.fixture(params=[
    SCREEN,
    SCREEN.replace('~/project', '~/my project'),
    SCREEN.replace('~/project', '~/project extra output'),
    SCREEN.replace(FOOTER, FOOTER + '\nextra output'),
    SCREEN.replace('first', 'first\nwrap1\nwrap2'),
    SCREEN.replace(FOOTER, FOOTER + '\nextra output\nmore output'),
    SCREEN.replace('first', 'first' + '\nwrap' * 71),
    SCREEN.replace('first', 'first' + '\nwrap' * 72),
    SCREEN.replace('first', 'first' + '\nwrap' * 79),
    SCREEN.replace('first', 'first' + '\nwrap' * 80),
    SCREEN.replace('first', 'first' + '\nwrap' * 100),
], ids=['original', 'space', 'suffix', 'trailing', 'wrap2', 'output2',
        '80-rows', '81-rows', 'at-bound', 'past-bound', 'clipped'])
def layout(request):
    return request.param


@pytest.fixture(params=['›', '› other', '❯', '>'])
def conflict(request, layout):
    return layout.replace('last', request.param)


@pytest.fixture(params=['styled', 'stripped'])
def ambiguous_screen(request, conflict):
    return triage.strip_attrs(conflict) if request.param == 'stripped' else conflict


def test_continuation_prompt_cannot_authorize_keys(monkeypatch, ambiguous_screen):
    panes, calls = transport(monkeypatch, [ambiguous_screen])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', 'new text')
    assert not [c for c in calls if 'send-keys' in c]
    assert triage.input_state(ambiguous_screen) == triage.INPUT_UNKNOWN
    assert triage.input_state(ambiguous_screen, for_submission=True) == triage.INPUT_UNKNOWN


def test_conflict_after_transient_ownership_blocks_submit(monkeypatch, ambiguous_screen):
    panes, calls = transport(monkeypatch, [READY, ambiguous_screen],
                             typed_frame=[OWNED, ambiguous_screen])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', 'x' * 513)
    assert any('-l' in c for c in keys(calls))
    assert not [c for c in keys(calls) if '-l' not in c]


def test_conflict_blocks_clear(monkeypatch, ambiguous_screen):
    monkeypatch.setattr(input_box, '_SETTLE_S', 0)
    panes = Panes([ambiguous_screen])
    result = input_box.clear(panes, 'worker')
    assert panes.keys == []
    assert result.verdict == input_box.UNKNOWN


def test_conflict_cannot_authorize_retry(monkeypatch, ambiguous_screen):
    panes, calls = transport(monkeypatch, [READY, ambiguous_screen])
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes.send('worker', SUBMITTED)
    assert [c[-1] for c in keys(calls) if '-l' not in c] == ['Enter']


def test_clear_stops_when_conflicting_prompt_appears(monkeypatch, ambiguous_screen):
    monkeypatch.setattr(input_box, '_SETTLE_S', 0)
    panes = Panes([OWNED, ambiguous_screen])
    result = input_box.clear(panes, 'worker')
    assert result.verdict == input_box.UNKNOWN
    assert panes.keys == ['C-e', 'C-u', 'BSpace']


def test_clean_empty_prompt_is_still_empty():
    screen = PROMPT + '\n\n' + FOOTER
    assert triage.input_state(screen) == triage.INPUT_EMPTY
    assert input_box.show(Panes([screen]), 'worker').verdict == input_box.EMPTY


@pytest.mark.parametrize('glyph', ['›', '❯', '>'])
def test_prompt_inside_body_before_long_tail_is_ambiguous(glyph):
    # The continuation can itself be outside the last eight rows.
    screen = SCREEN.replace('second', glyph + '\n' + 'wrapped\n' * 32)
    assert triage.input_state(screen) == triage.INPUT_UNKNOWN
    assert input_box.show(Panes([screen]), 'worker').verdict == input_box.UNKNOWN


def test_quoted_model_and_rule_do_not_separate_prompts():
    screen = SCREEN.replace('third', FOOTER + '\n' + '─' * 40).replace('last', PROMPT)
    assert triage.input_state(screen) == triage.INPUT_UNKNOWN
    assert not triage.input_evidence(screen)


@pytest.mark.parametrize('history_count', [1, 2])
@pytest.mark.parametrize('live,expected', [
    (SCREEN, triage.INPUT_QUEUED),
    (READY, triage.INPUT_PLACEHOLDER),
])
def test_dim_transcript_before_live_composer(history_count, live, expected):
    history = '\x1b[1;2m›\x1b[0m prior request\n  response\n' * history_count
    screen = history + live
    assert triage.input_state(screen) == expected
    if live == SCREEN:
        assert input_box._classify(screen)[2] == BODY
        assert not tmux._codex_owned_input(screen, BODY)


@pytest.mark.parametrize('second', ['›', '› other', '\x1b[1;2m›\x1b[0m prior'])
def test_dim_history_does_not_hide_conflicting_continuation(second):
    history = '\x1b[1;2m›\x1b[0m prior request\n  response\n'
    for screen in (history + SCREEN.replace('last', second), history + second + '\n' + FOOTER):
        assert triage.input_state(screen) == triage.INPUT_UNKNOWN
        assert triage.input_state(screen, for_submission=True) == triage.INPUT_UNKNOWN


def test_dim_history_alone_is_not_a_ready_composer():
    screen = '\x1b[1;2m›\x1b[0m earlier input\n' + FOOTER
    assert triage.input_state(screen, for_submission=True) == triage.INPUT_UNKNOWN
    assert input_box._classify(screen)[0] == input_box.UNKNOWN


@pytest.mark.parametrize("glyph", ["❯", ">"])
def test_non_codex_prompt_after_long_output(glyph):
    screen = "normal › output\n" * 100 + glyph
    assert triage.input_state(screen) == triage.INPUT_EMPTY


@pytest.mark.parametrize("glyph", ["❯", ">"])
def test_clipped_start_above_capture_with_model_footer(glyph):
    screen = "wrap\n" * 100 + glyph + "\n\n" + FOOTER
    assert triage.input_state(screen, for_submission=True) == triage.INPUT_UNKNOWN


@pytest.mark.parametrize('height', [24, 80, 88, 89])
@pytest.mark.parametrize('glyph', ['›', '❯', '>'])
@pytest.mark.parametrize('stripped', [False, True])
def test_only_continuation_visible(monkeypatch, height, glyph, stripped):
    full = SCREEN.replace('first', 'first' + '\nwrap' * 100).replace('last', glyph)
    if stripped:
        full = triage.strip_attrs(full)
    visible = '\n'.join(full.splitlines()[-height:])
    test_continuation_prompt_cannot_authorize_keys(monkeypatch, visible)
    test_conflict_after_transient_ownership_blocks_submit(monkeypatch, visible)
    test_conflict_blocks_clear(monkeypatch, visible)


@pytest.mark.parametrize("glyph", ["›", ">", "❯"])
@pytest.mark.parametrize("fixture", [0, 1])
def test_footerless_cropped_continuation(monkeypatch, glyph, fixture):
    from tests.test_codex_0177_footerless_composer import HELD, capture, with_body
    full = with_body(capture(HELD[fixture]), [PROMPT + "draft"] + ["  wrap"] * 100 + ["  " + glyph])
    visible = "\n".join(full.splitlines()[-24:])
    test_continuation_prompt_cannot_authorize_keys(monkeypatch, visible)
    test_conflict_after_transient_ownership_blocks_submit(monkeypatch, visible)
    test_conflict_cannot_authorize_retry(monkeypatch, visible)
    test_conflict_blocks_clear(monkeypatch, visible)


@pytest.mark.parametrize('height', [24, 80, 88])
@pytest.mark.parametrize('stripped', [False, True])
def test_legacy_shortcut_display_never_authorizes_clear(monkeypatch, height, stripped):
    full = SCREEN.replace('first', 'first' + '\nwrap' * 100).replace('last', '› other')
    full = full.rstrip() + '\n  ? for shortcuts'
    visible = '\n'.join(full.splitlines()[-height:])
    if stripped:
        visible = triage.strip_attrs(visible)
    test_continuation_prompt_cannot_authorize_keys(monkeypatch, visible)
    test_conflict_after_transient_ownership_blocks_submit(monkeypatch, visible)
    test_conflict_cannot_authorize_retry(monkeypatch, visible)
    monkeypatch.setattr(input_box, '_SETTLE_S', 0)
    panes = Panes([visible, READY])
    result = input_box.clear(panes, 'worker')
    assert panes.keys == []
    assert result.verdict == input_box.UNKNOWN
