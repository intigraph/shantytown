"""aegis-js1 cause 7: recover an unobserved Codex job start without ever retyping it."""
import pytest

from shantytown import codex_start_retry as r
from shantytown import tmux, triage
from shantytown.protocols import SubmissionObserved
from shantytown.tmux import PaneSubmissionUnverified

# The exact production strings (tmux.py, Tmux.send).
EMPTY = PaneSubmissionUnverified(
    "UNVERIFIED: Codex submission in st-eph-task-x not observed; "
    "body was not resent, check delivery before retrying")
STRANDED = PaneSubmissionUnverified(
    "UNVERIFIED: Codex submission in st-eph-task-x not observed; stranded input remains; "
    "body was not resent, check delivery before retrying")


class Panes:
    def __init__(self, *screens):
        self.screens, self.sent = list(screens), []

    def capture(self, *_a, **_k):
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]

    def send(self, session, body):
        self.sent.append(body)
        return "observed"


@pytest.fixture
def classify(monkeypatch):
    state = dict(owned=False, input=triage.INPUT_EMPTY)
    monkeypatch.setattr(tmux, "_codex_owned_input", lambda s, t: state["owned"])
    monkeypatch.setattr(tmux, "_codex_submission_busy", lambda s: "Working" in s)
    monkeypatch.setattr(triage, "input_state", lambda s: state["input"])
    return state


def call(panes, error, observe=3.0):
    clock = iter(range(0, 1000)).__next__
    return r.recover_unobserved_start(panes, "st-eph-task-x", "BODY", "<<END>>", error,
                                      observe=observe, poll=1, sleep=lambda _s: None,
                                      clock=clock)


def test_a_stranded_body_is_never_resubmitted_or_retyped(classify):
    """eph-review-d96f17: an owned body can be consumed between check and send."""
    classify.update(owned=True, input=triage.INPUT_QUEUED)
    panes = Panes("› BODY", "› ")
    with pytest.raises(PaneSubmissionUnverified) as raised:
        call(panes, STRANDED)
    assert raised.value is STRANDED and panes.sent == []


def test_recovery_never_calls_send_on_any_path(classify):
    class NoSend(Panes):
        def send(self, *_a):
            raise AssertionError("recovery must never send")
    for screens in (["› "], ["Working"], ["<<END>>"]):
        try:
            call(NoSend(*screens), EMPTY)
        except PaneSubmissionUnverified:
            pass


def test_busy_activity_alone_is_not_evidence_of_this_submission(classify):
    """eph-review-21c238: the startup turn can resume between idle check and send."""
    panes = Panes("Working (3s)")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes, EMPTY)
    assert panes.sent == []


def test_the_marker_appearing_later_is_observed_with_no_send(classify):
    panes = Panes("› ", "Working", "<<END>>\n› ")
    result = call(panes, EMPTY)
    assert isinstance(result, SubmissionObserved) and result.matches("st-eph-task-x", "BODY")
    assert panes.sent == []


def test_the_marker_in_the_transcript_is_observed_with_no_send(classify):
    panes = Panes("<<END>>\n› ")
    assert isinstance(call(panes, EMPTY), SubmissionObserved) and panes.sent == []


def test_a_consumed_body_with_no_visible_marker_is_never_retyped(classify):
    """eph-review-e66f27 negative control: an empty idle pane does not prove non-delivery."""
    panes = Panes("› ")
    with pytest.raises(PaneSubmissionUnverified) as raised:
        call(panes, EMPTY)
    assert raised.value is EMPTY and panes.sent == []


def test_empty_composer_message_never_takes_the_stranded_path(classify):
    classify.update(owned=True, input=triage.INPUT_QUEUED)   # even if the screen looks owned
    panes = Panes("› BODY")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes, EMPTY)
    assert panes.sent == []


def test_someone_elses_text_is_never_acted_on(classify):
    classify.update(input=triage.INPUT_QUEUED)
    panes = Panes("› other")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes, STRANDED)
    assert panes.sent == []


def test_other_unverified_variants_are_not_handled(classify):
    other = PaneSubmissionUnverified("UNVERIFIED: Codex queued input in p; not delivered")
    with pytest.raises(PaneSubmissionUnverified) as raised:
        call(Panes("› "), other)
    assert raised.value is other
