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


STARTUP = ('[from st startup] anchor text\n\n'
           '[startup inbox] Durable messages received while you were offline:\n'
           '\n[msg-1]\n-node ingest has the data.\n\n'
           'ST-STARTUP-INBOX-COMPLETE:msg-1')


@pytest.mark.parametrize('body', [
    STARTUP,
    STARTUP.replace('ST-STARTUP-INBOX-COMPLETE:msg-1',
                    'ST-STARTUP-ANCHOR-COMPLETE:owen:0123456789abcdef'),
])
def test_crew_startup_body_is_framed_and_settled_before_enter(monkeypatch, body):
    # A relaunched crew Codex 0.177 kept its unframed startup body typed and
    # unsubmitted: Enter landed inside the paste burst. The crew pane name is
    # not ephemeral, so only the startup body itself can select the framing.
    panes, calls = transport(monkeypatch, [READY])
    looks = []
    def capture(*args, **kwargs):
        raw = [c for c in calls if 'send-keys' in c]
        if any(c[-1] == 'Enter' for c in raw):
            return BUSY
        if not raw:
            return READY
        looks.append(1)
        return OWNED
    monkeypatch.setattr(panes, 'capture', capture)
    panes._send('owen', body)
    raw = [c for c in calls if 'send-keys' in c]
    assert raw[0][-7:] == START
    end = next(i for i, c in enumerate(raw) if c[-7:] == END)
    assert raw[end + 1][-1] == 'Enter'
    # The settled-composer wait ran: Enter only after repeated identical frames.
    assert len(looks) > tmux._CODEX_LAUNCH_STABLE_POLLS


@pytest.mark.parametrize('body', [
    BODY,
    '[from st startup] ' + BODY,                          # sender without marker
    BODY + '\nST-STARTUP-INBOX-COMPLETE:msg-1',            # marker without sender
    STARTUP + '\nplus a trailing line',                    # marker not last
])
def test_ordinary_crew_messages_are_not_launch_bodies(body):
    assert not tmux._codex_launch_body('owen', body)


def test_launch_body_selection():
    assert tmux._codex_launch_body('owen', STARTUP)
    assert tmux._codex_launch_body('owen', STARTUP + '\n')
    assert tmux._codex_launch_body('st-eph-task-abc123', BODY)
    # Configured name lists give eph-<job>-<short> and, once taken, -<N>.
    assert tmux._codex_launch_body('st-eph-task-dilo', BODY)
    assert tmux._codex_launch_body('st-eph-task-dilo-3', BODY)
    assert not tmux._codex_launch_body('st-eph-task-dilo-x', BODY)


def test_a_long_crew_body_is_one_framed_paste_submitted_after_the_composer_settles(monkeypatch):
    # A multi-line notice longer than one chunk to an ordinary crew Codex pane.
    panes, calls = transport(monkeypatch, [READY])
    body = ('[from st fleet tend] UNRANKED SEEDS (3):\n' + (BODY + '\n') * 40).rstrip('\n')
    assert len(body) > tmux._SEND_CHUNK
    frames = iter(['› [Pasted Content 1073 chars] #1', '› [Pasted Content 1073 chars] #2'])

    def capture(*args, **kwargs):
        raw = [c for c in calls if 'send-keys' in c]
        if not raw:
            return READY
        if any(c[-1] == 'Enter' for c in raw):
            return BUSY
        # Still ingesting: the composer repaints before it settles.
        return next(frames, OWNED)
    monkeypatch.setattr(panes, 'capture', capture)
    panes._send('masrani', body)
    raw = [c for c in calls if 'send-keys' in c]
    assert raw[0][-7:] == START
    assert sum(c[-7:] == END for c in raw) == 1
    end = next(i for i, c in enumerate(raw) if c[-7:] == END)
    assert raw[end + 1][-1] == 'Enter'
    assert sum(c[-1] == 'Enter' for c in keys(calls)) == 1


def test_a_body_within_one_chunk_keeps_the_unframed_transport(monkeypatch):
    panes, calls = transport(monkeypatch, [READY, BUSY])
    panes._send('masrani', 'x' * tmux._SEND_CHUNK)
    assert not any(c[-7:] in (START, END) for c in calls)
    assert not tmux._codex_framed_body('masrani', 'x' * tmux._SEND_CHUNK)
    assert tmux._codex_framed_body('masrani', 'x' * (tmux._SEND_CHUNK + 1))
