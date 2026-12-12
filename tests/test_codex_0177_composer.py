"""Codex 0.177.1 frames its composer with grey rules above and below.

The fixture is a real 80x24 capture of an idle crew pane (paths sanitized):
header model warning, the rule-framed placeholder composer, model footer and
the "⚠ 3 warnings · f2 to view" row. The lower rule used to be read as typed
text, so every idle Codex pane reported TYPED and was refused dispatch.
"""
from pathlib import Path

from shantytown import input_box, tmux, triage

PLACEHOLDER = '\x1b[2mAsk Codex to do anything\x1b[0m'


def capture():
    return (Path(__file__).parent / 'fixtures/codex_input/codex-0177-placeholder-80x24.txt').read_text()


def with_body(body):
    screen = capture()
    assert PLACEHOLDER in screen
    return screen.replace(PLACEHOLDER, body)


def test_captured_placeholder_screen_is_ghost_not_typed():
    screen = capture()
    assert triage.input_state(screen) == triage.INPUT_PLACEHOLDER
    assert triage.work_state(screen, True) != triage.QUEUED
    verdict, evidence, _ = input_box._classify(screen)
    assert verdict in (input_box.GHOST, input_box.EMPTY)
    assert '─' not in triage.strip_attrs(evidence)


def test_typed_text_on_the_same_screen_is_typed():
    screen = with_body('typed fixture request')
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert triage.work_state(screen, True) == triage.QUEUED
    verdict, _, text = input_box._classify(screen)
    assert verdict == input_box.TYPED
    assert text == 'typed fixture request'
    assert tmux._codex_owned_input(screen, 'typed fixture request')


def test_interior_rule_cannot_hide_text_typed_after_it():
    body = 'owned fixture\n' + '─' * 40 + '\nforeign suffix'
    screen = with_body(body)
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert 'foreign suffix' in triage.input_evidence(screen)
    assert not tmux._codex_owned_input(screen, 'owned fixture')


def test_trailing_rule_trim_leaves_a_body_row():
    rows = ['› x', '─' * 40]
    assert triage.codex_body_end(rows, 0, 2) == 1
    assert triage.codex_body_end(['─' * 40], 0, 1) == 1
