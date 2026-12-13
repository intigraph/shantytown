"""Codex 0.177 drops its footer when a held prompt fills the composer.

The fixtures are scrubbed captures of two crew panes whose startup prompts sat
unsubmitted (0.177.3, and the same shape on 0.177.1): header, the grey upper
rule, a bold `›` body with the dim `↑` scroll marker, and the lower rule as
the LAST row — no model footer and no shortcuts row. The reader anchored only
on that footer, so `st agent input --show` printed NO-BOX for an hour while
the prompt waited for Enter.
"""
from pathlib import Path

import pytest

from shantytown import input_box, triage

FIXTURES = Path(__file__).parent / 'fixtures/codex_input'
HELD = ['codex-0177.3-held-startup.ansi', 'codex-0177.1-held-startup.ansi']
PLACEHOLDER = '\x1b[1m\x1b[39m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m'


def capture(name):
    return (FIXTURES / name).read_text()


def with_body(screen, body_rows):
    """Replace everything between the two rules with `body_rows`."""
    rows = screen.rstrip('\n').split('\n')
    rules = [i for i, row in enumerate(rows) if '─' * 20 in row]
    upper, lower = rules[-2], rules[-1]
    return '\n'.join(rows[:upper + 1] + body_rows + rows[lower:]) + '\n'


@pytest.mark.parametrize('name', HELD)
def test_held_startup_prompt_is_typed_not_no_box(name):
    screen = capture(name)
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert triage.work_state(screen, True) == triage.QUEUED
    verdict, evidence, text = input_box._classify(screen)
    assert verdict == input_box.TYPED
    assert 'ST-STARTUP-' in text
    assert '─' not in triage.strip_attrs(evidence)


@pytest.mark.parametrize('name', HELD)
def test_empty_footerless_composer_is_ghost(name):
    screen = with_body(capture(name), [PLACEHOLDER])
    assert triage.input_state(screen) == triage.INPUT_PLACEHOLDER
    assert triage.work_state(screen, True) != triage.QUEUED
    verdict, _, _ = input_box._classify(screen)
    assert verdict == input_box.GHOST


def test_bare_prompt_without_text_is_empty():
    screen = with_body(capture(HELD[0]), ['\x1b[1m\x1b[39m›\x1b[0m '])
    assert triage.input_state(screen) == triage.INPUT_EMPTY
    assert input_box._classify(screen)[0] == input_box.EMPTY


def test_prompt_without_upper_rule_stays_no_box():
    # A `›` glyph in ordinary output above a lone rule is not a composer frame.
    screen = capture(HELD[0])
    rows = screen.rstrip('\n').split('\n')
    upper = [i for i, row in enumerate(rows) if '─' * 20 in row][-2]
    del rows[upper]
    screen = '\n'.join(rows) + '\n'
    assert triage.input_state(screen) == triage.INPUT_ABSENT
    assert input_box._classify(screen)[0] == input_box.ABSENT


def test_undimmed_prompt_glyph_stays_no_box():
    # Only the bold glyph Codex paints on its live composer opens the frame.
    screen = capture(HELD[0])
    assert '\x1b[1m\x1b[39m›' in screen
    screen = screen.replace('\x1b[1m\x1b[39m›', '\x1b[39m›')
    assert triage.input_state(screen) == triage.INPUT_ABSENT


def test_screen_not_ending_on_a_rule_stays_no_box():
    screen = capture(HELD[0]).rstrip('\n') + '\nlater output row\n'
    assert triage.input_state(screen) == triage.INPUT_ABSENT
