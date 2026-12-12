"""A wide idle Codex 0.177.1 pane must read its dim placeholder as GHOST.

The fixture is a real full-width capture of an idle crew pane (paths
sanitized): the rule-framed composer holding only the SGR 2 placeholder after
the bold prompt glyph, the model footer and a "⚠ 2 warnings" row. A build
without the frame-rule fix reported it TYPED "Ask Codex to do anything"; the
stranded-input watch then held the pane as occupied and refused every later
send. The 80-column capture in test_codex_0177_composer covers the narrow
layout; this one pins the width where it was seen in service.
"""
from pathlib import Path

from shantytown import input_box, tmux, triage

PLACEHOLDER = '\x1b[2mAsk Codex to do anything\x1b[0m'


def capture():
    return (Path(__file__).parent / 'fixtures/codex_input/codex-0177-placeholder-wide.txt').read_text()


class Panes:
    def __init__(self, screen):
        self.screen = screen

    def capture(self, pane, attrs=False):
        assert attrs, 'the dim attribute is the whole verdict; never read without it'
        return self.screen


def test_fixture_is_the_observed_evidence():
    screen = capture()
    assert '\x1b[1m\x1b[39m›\x1b[0m ' + PLACEHOLDER in screen
    assert '2 warnings' in triage.strip_attrs(screen)


def test_show_reads_the_placeholder_as_ghost_not_typed():
    report = input_box.show(Panes(capture()), 'pane')
    assert report.verdict in (input_box.GHOST, input_box.EMPTY)
    assert report.verdict != input_box.TYPED
    assert '─' not in triage.strip_attrs(report.evidence)


def test_placeholder_does_not_occupy_the_composer():
    screen = capture()
    # delivery's occupied-composer watch refuses sends only on INPUT_QUEUED.
    assert triage.input_state(screen) == triage.INPUT_PLACEHOLDER
    assert triage.work_state(screen, True) != triage.QUEUED
    assert not tmux._codex_owned_input(screen, 'Ask Codex to do anything')


def test_real_text_in_the_same_composer_still_reads_typed():
    # The fix must not turn a real stranded line into a ghost: it would then be
    # overwritten by the next send instead of being reported.
    screen = capture().replace(PLACEHOLDER, 'half-written operator note')
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    report = input_box.show(Panes(screen), 'pane')
    assert report.verdict == input_box.TYPED
    assert report.text == 'half-written operator note'


def test_typed_text_ahead_of_dim_text_still_reads_typed():
    screen = capture().replace(PLACEHOLDER, 'typed ' + PLACEHOLDER)
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert input_box.show(Panes(screen), 'pane').verdict == input_box.TYPED
