"""A signed-out Codex is named at launch and held at admission, never typed into.

The fixture is the pane captured at a failed launch on a macOS host running
codex-cli 0.163.0, whose saved ChatGPT login had a revoked refresh token.
"""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import codex_auth, ephemeral as eph, tmux
from test_codex_submission import BODY, OWNED, READY, keys, transport

SIGNED_OUT = (Path(__file__).parent / 'fixtures' / 'codex_input'
              / 'codex-0163-signed-out.ansi').read_text()


def test_the_captured_sign_in_screen_is_signed_out():
    assert codex_auth.signed_out(SIGNED_OUT)


@pytest.mark.parametrize('screen', [
    READY,
    OWNED,
    # An agent quoting the menu still has its composer.
    '  > 1. Sign in with ChatGPT\n  2. Sign in with Device Code\n' + READY,
    # One menu row alone is a line anything can print.
    '  1. Sign in with ChatGPT\n  Press enter to continue\n',
    '',
])
def test_a_composer_or_a_partial_menu_is_not_signed_out(screen):
    assert not codex_auth.signed_out(screen)


def test_send_refuses_the_sign_in_menu_before_typing_anything(monkeypatch):
    panes, calls = transport(monkeypatch, [SIGNED_OUT])
    with pytest.raises(tmux.PaneCodexSignedOut, match='signed out'):
        panes.send('worker', BODY)
    assert keys(calls) == []


def test_send_stops_when_the_menu_replaces_the_composer_mid_paste(monkeypatch):
    # Measured order: composer first, then the token refresh fails and the
    # menu is drawn while the body is being typed.
    panes, calls = transport(monkeypatch, [READY], typed_frame=SIGNED_OUT)
    with pytest.raises(tmux.PaneCodexSignedOut):
        panes.send('worker', BODY)
    sent = keys(calls)
    assert sent and all(c[-1] not in ('Enter', 'Tab') for c in sent)
    # The refusal is immediate: one settle and no poll wait after it.
    assert sum(1 for c in calls if c == ('sleep', tmux._CODEX_TYPED_POLL_S)) == 0


def test_the_named_failure_is_still_never_resent():
    assert issubclass(tmux.PaneCodexSignedOut, tmux.PaneSubmissionUnverified)


def test_the_hold_lasts_until_auth_json_changes(tmp_path):
    auth = tmp_path / 'home' / 'auth.json'
    auth.parent.mkdir()
    auth.write_text('{}')
    assert codex_auth.refusal(tmp_path) == ''
    codex_auth.mark(tmp_path, 'st-job', auth)
    assert 'signed out' in codex_auth.refusal(tmp_path)
    # Unchanged credentials: still held, on every read.
    assert 'signed out' in codex_auth.refusal(tmp_path)
    # A new `codex login` rewrites the file.
    auth.write_text('{"new": true, "longer": "than before"}')
    assert codex_auth.refusal(tmp_path) == ''
    assert not (tmp_path / 'ephemeral' / codex_auth.MARKER_NAME).exists()


def test_an_unreadable_auth_file_keeps_the_hold(tmp_path):
    auth = tmp_path / 'auth.json'
    auth.write_text('{}')
    codex_auth.mark(tmp_path, 'st-job', auth)
    auth.unlink()
    assert 'signed out' in codex_auth.refusal(tmp_path)


def test_a_hold_with_no_auth_file_to_watch_expires(tmp_path):
    codex_auth.mark(tmp_path, 'st-job', None)
    marker = tmp_path / 'ephemeral' / codex_auth.MARKER_NAME
    assert 'signed out' in codex_auth.refusal(tmp_path)
    old = marker.stat().st_mtime - codex_auth.UNWATCHED_HOLD_S - 5
    os.utime(marker, (old, old))
    assert codex_auth.refusal(tmp_path) == ''


def test_auth_file_sits_beside_the_job_codex_config(tmp_path):
    assert codex_auth.auth_file(str(tmp_path / 'worker' / 'config.toml')) == (
        tmp_path / 'worker' / 'auth.json')
    assert codex_auth.auth_file(None) is None


def test_launcher_marks_the_host_from_the_job_codex_config(tmp_path):
    from shantytown import cli
    home = tmp_path / 'settings' / 'codex' / 'worker'
    home.mkdir(parents=True)
    (home / 'auth.json').write_text('{}')
    cli._mark_codex_signed_out(SimpleNamespace(root=tmp_path),
                               {'codex_trust_config': str(home / 'config.toml')}, 'st-job')
    record = json.loads((tmp_path / 'ephemeral' / codex_auth.MARKER_NAME).read_text())
    assert record['auth'] == str(home / 'auth.json') and record['fingerprint']


def test_admission_queues_codex_jobs_while_held_and_lets_claude_through(tmp_path):
    from shantytown import config
    policy = config.Ephemeral(max_agents=10)
    plan = dict(root=tmp_path, policy=policy, actor='boss', administrator='boss',
                host=None, now=1_800_000_000.0, role_of=lambda n: 'administrator')
    codex_auth.mark(tmp_path, 'st-job', None)
    with pytest.raises(eph.OverCap, match='Codex is signed out on this host'):
        eph.plan(eph.Request(job='task', item='it-1', harness='codex'), **plan)
    eph.plan(eph.Request(job='task', item='it-2', harness='claude'), **plan)
    (tmp_path / 'ephemeral' / codex_auth.MARKER_NAME).unlink()
    eph.plan(eph.Request(job='task', item='it-3', harness='codex'), **plan)
