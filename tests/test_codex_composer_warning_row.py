"""A footerless Codex composer can still end on the warning row.

The fixture is a scrubbed capture of a crew pane whose tend notice ("Cycle
REFUSED and withdrawn ... Submit one NEW request") sat unsubmitted in the
composer: the grey upper rule, a bold `›` body, the lower rule, and then
"⚠ 1 warning · f2 to view" as the last row, with no model footer. The
footerless reader required the lower rule to be the LAST row, so
`st agent input --show` printed NO-BOX and neither --clear nor tend could act.
"""
from pathlib import Path

from shantytown import input_box, tmux, triage

FIXTURE = Path(__file__).parent / 'fixtures/codex_input/codex-0177-held-notice-warning-row.ansi'


def capture():
    return FIXTURE.read_text()


def test_held_notice_above_warning_row_is_typed_not_no_box():
    screen = capture()
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert triage.work_state(screen, True) == triage.QUEUED
    verdict, evidence, text = input_box._classify(screen)
    assert verdict == input_box.TYPED
    assert text.startswith('[from st fleet tend] Cycle REFUSED and withdrawn.')
    assert 'reissue an accepted request.' in text
    plain = triage.strip_attrs(evidence)
    assert '─' not in plain and 'f2 to view' not in plain


def test_tend_can_recognise_its_own_held_notice():
    screen = capture()
    body = triage.strip_attrs(triage.codex_composer(screen)).lstrip()[1:].strip()
    assert tmux._codex_owned_input(screen, body)


def test_warning_row_without_the_lower_rule_stays_no_box():
    rows = capture().rstrip('\n').split('\n')
    del rows[-2]
    screen = '\n'.join(rows) + '\n'
    assert triage.input_state(screen) == triage.INPUT_ABSENT
    assert input_box._classify(screen)[0] == input_box.ABSENT


def test_other_row_after_the_lower_rule_stays_no_box():
    rows = capture().rstrip('\n').split('\n')
    rows[-1] = '  later output row'
    screen = '\n'.join(rows) + '\n'
    assert triage.input_state(screen) == triage.INPUT_ABSENT


def test_body_mentioning_codex_is_not_taken_for_a_footer():
    # The footer reader matched "codex" in the body, found no shortcuts row
    # and returned no composer without trying the rule-framed reader.
    screen = capture().replace('reissue an accepted request.',
                               'reissue an accepted codex request.')
    assert triage.input_state(screen) == triage.INPUT_QUEUED
    assert input_box._classify(screen)[0] == input_box.TYPED
