"""aegis-js1 cause 7: retry an unobserved Codex job start only when provably undelivered."""
import pytest

from shantytown import codex_start_retry as r
from shantytown import tmux, triage
from shantytown.tmux import PaneSubmissionUnverified

UNOBSERVED = PaneSubmissionUnverified(
    "UNVERIFIED: Codex submission in st-eph-task-x not observed; body was not resent, "
    "check delivery before retrying")


class Panes:
    def __init__(self, screen):
        self.screen, self.sent = screen, []

    def capture(self, *_a, **_k):
        return self.screen

    def send(self, session, body):
        self.sent.append((session, body))
        return "observed"


@pytest.fixture
def classify(monkeypatch):
    state = dict(owned=False, busy=False, input=triage.INPUT_EMPTY)
    monkeypatch.setattr(tmux, "_codex_owned_input", lambda s, t: state["owned"])
    monkeypatch.setattr(tmux, "_codex_submission_busy", lambda s: state["busy"])
    monkeypatch.setattr(triage, "input_state", lambda s: state["input"])
    return state


def call(panes, error=UNOBSERVED):
    return r.retry_unobserved_start(panes, "st-eph-task-x", "BODY", "<<END-MARK>>", error,
                                    sleep=lambda _s: None)


def test_body_stranded_in_composer_is_submitted_once(classify):
    classify.update(owned=True, input=triage.INPUT_QUEUED)
    panes = Panes("› BODY")
    assert call(panes) == "observed" and panes.sent == [("st-eph-task-x", "BODY")]


def test_empty_idle_pane_with_no_marker_retypes_once(classify):
    panes = Panes("› ")
    assert call(panes) == "observed" and len(panes.sent) == 1


def test_marker_in_history_never_resends(classify):
    panes = Panes("... <<END-MARK>> ...\n› ")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes)
    assert panes.sent == []


def test_busy_codex_never_resends(classify):
    classify.update(busy=True)
    panes = Panes("Working")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes)
    assert panes.sent == []


def test_someone_elses_text_in_composer_never_resends(classify):
    classify.update(owned=False, input=triage.INPUT_QUEUED)
    panes = Panes("› other text")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes)
    assert panes.sent == []


def test_other_unverified_variants_are_not_retried(classify):
    panes = Panes("› ")
    other = PaneSubmissionUnverified("UNVERIFIED: empty composer in p not confirmed; nothing added")
    with pytest.raises(PaneSubmissionUnverified) as raised:
        call(panes, other)
    assert raised.value is other and panes.sent == []


def test_a_failed_retry_is_not_retried_again(classify):
    class Failing(Panes):
        def send(self, session, body):
            self.sent.append(body)
            raise UNOBSERVED
    panes = Failing("› ")
    with pytest.raises(PaneSubmissionUnverified):
        call(panes)
    assert len(panes.sent) == 1
