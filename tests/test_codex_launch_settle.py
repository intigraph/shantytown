"""A launch must let Codex finish ingesting a large paste before Enter."""
import pytest

from shantytown import tmux
from test_codex_submission import BODY, READY, BUSY, FOOTER, transport, keys


def pane(monkeypatch, *, changing=False):
    panes, calls = transport(monkeypatch, [READY])
    monkeypatch.setattr(panes, '_codex_native_probe', lambda *_: None)
    frames = []

    def capture(*args, **kwargs):
        sent = keys(calls)
        if not sent:
            return READY
        if any(c[-1] == 'Enter' for c in sent):
            # Model the TUI swallowing Enter while the paste is still
            # arriving. Only a settled composer can start the turn.
            if len(frames) >= 9 and not changing:
                return BUSY
        n = len(frames)
        text = str(n) if changing or n < 3 else '4096'
        screen = '\x1b[1m›\x1b[0m prefix [Pasted Content ' + text + ' chars]\n' + FOOTER
        frames.append(screen)
        return screen

    monkeypatch.setattr(panes, 'capture', capture)
    return panes, calls, frames


def test_large_folded_paste_settles_before_first_enter(monkeypatch):
    panes, calls, frames = pane(monkeypatch)
    assert panes._send('st-eph-task-abc123', BODY).matches('st-eph-task-abc123', BODY)
    assert len(frames) >= 9
    assert [c[-1] for c in keys(calls)] == [BODY, 'Enter']


def test_never_settled_paste_is_bounded_and_gets_no_enter(monkeypatch):
    panes, calls, frames = pane(monkeypatch, changing=True)
    with pytest.raises(tmux.PaneSubmissionUnverified):
        panes._send('st-eph-task-abc123', BODY)
    assert len(frames) == tmux._CODEX_TYPED_POLLS
    assert [c[-1] for c in keys(calls)] == [BODY]
