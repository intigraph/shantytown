"""Startup input must be a single framed paste before its separate Enter."""
import pytest

from shantytown import tmux
from test_codex_submission import BODY, READY, BUSY, OWNED, transport, keys

START = ['-H', '1b', '5b', '32', '30', '30', '7e']
END = ['-H', '1b', '5b', '32', '30', '31', '7e']


@pytest.mark.parametrize('observed', [True, False])
def test_launch_frames_all_chunks_and_never_retypes_after_submit(monkeypatch, observed):
    panes, calls = transport(monkeypatch, [READY])
    body = BODY * 80 + ';'
    def capture(*args, **kwargs):
        raw = [c for c in calls if 'send-keys' in c]
        if not raw:
            return READY
        if any(c[-1] == 'Enter' for c in raw):
            return BUSY if observed else '› clipped tail\n  gpt-6 high · /workspace'
        return OWNED
    monkeypatch.setattr(panes, 'capture', capture)
    if observed:
        panes._send('st-eph-task-abc123', body)
    else:
        with pytest.raises(tmux.PaneSubmissionUnverified):
            panes._send('st-eph-task-abc123', body)
    raw = [c for c in calls if 'send-keys' in c]
    assert raw[0][-7:] == START
    assert sum(c[-7:] == START for c in raw) == 1
    assert sum(c[-7:] == END for c in raw) == 1
    end = next(i for i, c in enumerate(raw) if c[-7:] == END)
    assert all('-l' in c or '-H' in c for c in raw[1:end])
    assert raw[end + 1][-1] == 'Enter'
    assert len(raw) == end + 2
    encoded = ''.join(c[-1] if '-l' in c else
                      bytes.fromhex(''.join(c[c.index('-H') + 1:])).decode()
                      for c in raw[1:end])
    assert encoded == body
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1


def test_crew_and_unsubmitted_text_keep_existing_transport(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, BUSY])
    panes._send('worker', BODY)
    assert not any(c[-7:] in (START, END) for c in calls)
    calls.clear()
    panes._send('st-eph-task-abc123', BODY, submit=False)
    assert not any(c[-7:] in (START, END) for c in calls)
