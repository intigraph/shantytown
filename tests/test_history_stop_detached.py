"""Stop returns while a scoped archive worker is still active."""
import contextlib
import fcntl
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time

import pytest

HOOK = Path(__file__).resolve().parents[1] / 'scripts/st-history-stop-hook.sh'


def wait_for(path):
    deadline = time.monotonic() + 4
    while not path.exists():
        assert time.monotonic() < deadline, str(path)
        time.sleep(.02)


def test_detached_worker_does_not_hold_harness_pipes_and_is_single_flight(tmp_path):
    hook = tmp_path / HOOK.name
    shutil.copy2(HOOK, hook)
    shutil.copy2(HOOK.with_name('history_worker.py'), tmp_path)
    capture = tmp_path / 'st-history-capture.sh'
    capture.write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$ST_HISTORY_DIR/started"
while [ ! -f "$ST_HISTORY_DIR/release" ]; do sleep .02; done
echo diagnostic
''')
    capture.chmod(0o700)
    scrub = tmp_path / 'st-history-scrub.sh'
    scrub.write_text('''#!/bin/bash
printf '%s\\n' "$*" > "$ST_HISTORY_DIR/scrubbed"
exit 2
''')
    scrub.chmod(0o700)
    raw = tmp_path / 'raw'
    env = dict(os.environ, SHANTY_AGENT='tester', ST_HISTORY_DIR=str(raw))
    start = time.monotonic()
    try:
        result = subprocess.run([str(hook)], env=env, capture_output=True, timeout=1)
        assert time.monotonic() - start < 1
        assert result.returncode == 0 and result.stdout == b''
        wait_for(raw / 'started')
        assert not (raw / 'hook.log').exists()  # positive slow-worker control
        # Worker lock remains live after the parent exits; overlapping stops
        # don't enqueue an expensive rescan each.
        for _ in range(3):
            subprocess.run([str(hook), '--worker'], env=env, capture_output=True,
                           check=True, timeout=1)
        assert (raw / 'started').read_text().splitlines() == ['--agent tester']
    finally:
        raw.mkdir(exist_ok=True)
        (raw / 'release').touch()
    wait_for(raw / 'hook.log')
    # Three stops during the capture become ONE further capture, which sees their
    # records, and one scrub covers both.
    assert len((raw / 'hook.log').read_text().splitlines()) == 1
    assert (raw / 'started').read_text().splitlines() == ['--agent tester'] * 2
    assert not (raw / '.stop-worker-tester.pending').exists()
    assert (raw / 'scrubbed').read_text().strip() == '--agent tester'
    assert 'rc=1' in (raw / 'hook.log').read_text()  # scrub failure remains visible
    assert 'diagnostic' in (raw / 'worker.log').read_text()
    assert (raw / 'worker.log').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('lock_rc', [74, 127])
def test_lock_errors_are_logged_failures_not_contention(tmp_path, lock_rc):
    raw = tmp_path / 'raw'
    raw.mkdir()
    fake = tmp_path / 'flock'
    fake.write_text(f'#!/bin/sh\nexit {lock_rc}\n')
    fake.chmod(0o700)
    env = dict(os.environ, SHANTY_AGENT='tester', ST_HISTORY_DIR=str(raw),
               PATH=str(tmp_path) + ':' + os.environ['PATH'])
    result = subprocess.run([str(HOOK), '--worker'], env=env,
                            capture_output=True, text=True, timeout=2)
    assert result.returncode == 1
    assert f'flock rc={lock_rc}' in result.stderr
    assert 'already active' not in result.stderr
    assert 'rc=1' in (raw / 'hook.log').read_text()
    assert not (raw / 'manifest.tsv').exists()


# --- one scrub at a time on the host ------------------------------------------

def host(tmp_path, scrub):
    """The real hook with a capture that only logs, and the given scrub."""
    shutil.copy2(HOOK, tmp_path)
    shutil.copy2(HOOK.with_name('history_worker.py'), tmp_path)
    for name, body in (('capture', 'echo "$2" >> "$ST_HISTORY_DIR/captured"'), ('scrub', scrub)):
        script = tmp_path / f'st-history-{name}.sh'
        script.write_text(f'#!/bin/bash\n{body}\n')
        script.chmod(0o700)
    raw = tmp_path / 'raw'
    raw.mkdir(mode=0o700)

    def stop(agent, *args):
        return [str(tmp_path / HOOK.name), *args], dict(
            os.environ, SHANTY_AGENT=agent, ST_HISTORY_DIR=str(raw))
    return raw, stop


def lines(path):
    return path.read_text().splitlines() if path.exists() else []


def until(condition, what):
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(.02)


def held(path):
    try:
        with open(path) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def test_scrubs_wait_for_each_other_but_no_stop_waits(tmp_path):
    raw, stop = host(tmp_path, '''
mkdir "$ST_HISTORY_DIR/running" || echo "$2" >> "$ST_HISTORY_DIR/overlap"
sleep .3
rmdir "$ST_HISTORY_DIR/running"
echo "$2" >> "$ST_HISTORY_DIR/scrubbed"
''')
    with open(raw / '.scrub.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a scrub of another agent is active
        for agent in ('one', 'two', 'three'):
            command, env = stop(agent)
            # It returns although the lock is held for the whole of this block.
            assert subprocess.run(command, env=env, timeout=20).returncode == 0
        until(lambda: len(lines(raw / 'captured')) == 3, 'capture waited for a scrub')
        until(lambda: held(raw / '.stop-scrub-one.lock'), 'the worker does not wait')
        # Later stops of a waiting worker capture at once; its one scrub covers them.
        for _ in range(3):
            command, env = stop('one', '--worker')
            late = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
            assert late.returncode == 0 and 'it will cover this stop' in late.stderr
        assert sorted(lines(raw / 'captured')) == ['one'] * 4 + ['three', 'two']
        assert lines(raw / 'scrubbed') == []
    until(lambda: len(lines(raw / 'hook.log')) == 3, 'a waiting worker was lost')
    assert sorted(lines(raw / 'scrubbed')) == ['one', 'three', 'two']
    assert lines(raw / 'overlap') == []


def test_killed_scrub_does_not_block_the_next_one(tmp_path):
    raw, stop = host(tmp_path, '[ "$2" != dead ] || { touch "$ST_HISTORY_DIR/held"; exec sleep 60; }')
    command, env = stop('dead', '--worker')
    holder = subprocess.Popen(command, env=env, start_new_session=True,
                              stderr=subprocess.DEVNULL)
    try:
        until((raw / 'held').exists, 'the holder did not start')
        with open(raw / '.scrub.lock') as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # it does hold the lock
    finally:
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait()
    command, env = stop('next', '--worker')
    subprocess.run(command, env=env, capture_output=True, timeout=20)
    assert [line.split('\t')[1] for line in lines(raw / 'hook.log')] == ['next']
    assert 'rc=0' in lines(raw / 'hook.log')[0]
    assert (raw / '.scrub.lock').stat().st_mode & 0o777 == 0o600


def test_unusable_scrub_lock_is_a_logged_failure_and_nothing_is_scrubbed(tmp_path):
    raw, stop = host(tmp_path, 'touch "$ST_HISTORY_DIR/scrubbed"')
    (raw / '.scrub.lock').mkdir()
    command, env = stop('tester', '--worker')
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1 and 'scrub lock failed' in result.stderr
    assert 'rc=1' in (raw / 'hook.log').read_text()
    assert not (raw / 'scrubbed').exists()


# --- the same with the real capture and scrub, on made-up transcripts ----------

class Host:
    def __init__(self, root):
        self.raw, self.out, self.claude = root / 'raw', root / 'out', root / 'claude'
        self.pause, self.paused = root / 'pause', root / 'paused'
        self.children = []
        self.env = dict(os.environ, ST_HISTORY_DIR=str(self.raw),
                        ST_HISTORY_SCRUBBED_DIR=str(self.out),
                        ST_CLAUDE_ROOT=str(self.claude), ST_CODEX_ROOT=str(root / 'none'),
                        ST_HISTORY_SCRUB_WAIT='60')

    def say(self, agent, text):
        """The agent's live transcript grows by one record."""
        path = self.claude / f'crew-{agent}' / 'live.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as stream:
            stream.write('{"text": "%s"}\n' % text)

    def stop(self, agent):
        """One turn end, as a harness runs it: the worker is detached."""
        subprocess.run([str(HOOK)], env=dict(self.env, SHANTY_AGENT=agent),
                       check=True, timeout=20)

    def start(self, *command, **env):
        child = subprocess.Popen([str(part) for part in command], env=dict(self.env, **env),
                                 start_new_session=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.children.append(child)
        return child

    def worker(self, agent):
        return self.start(HOOK, '--worker', SHANTY_AGENT=agent)

    def kill(self, child):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)  # reaches a stopped process too
        child.wait()
        self.children.remove(child)

    def paused_manual_scrub(self, agent):
        """A scrub that is alive but stuck: stopped while it reads a transcript."""
        self.pause.mkdir()
        (self.pause / 'sitecustomize.py').write_text(
            'import os, signal, sys\n'
            'def pause(event, args):\n'
            f"    if event == 'open' and str(args[0]).startswith({str(self.raw)!r}):\n"
            f'        os.close(os.open({str(self.paused)!r}, os.O_CREAT | os.O_WRONLY))\n'
            '        os.kill(os.getpid(), signal.SIGSTOP)\n'
            'sys.addaudithook(pause)\n')
        child = self.start(HOOK.with_name('st-history-scrub.sh'), '--agent', agent, '--full',
                           PYTHONPATH=str(self.pause))
        until(self.paused.exists, 'the manual scrub did not start')
        return child

    def has(self, root, agent, text):
        path = root / agent / 'live.jsonl'
        return path.exists() and text in path.read_text()

    def log(self, agent):
        return [line.split('\t')[3:] for line in lines(self.raw / 'hook.log')
                if line.split('\t')[1] == agent]


@pytest.fixture
def real(tmp_path):
    host = Host(tmp_path)
    yield host
    for child in list(host.children):
        host.kill(child)


def test_a_stuck_scrub_stops_no_capture_and_is_logged(real):
    real.env['ST_HISTORY_SCRUB_WAIT'] = '1'
    real.say('a', 'a0')
    real.stop('a')
    until(lambda: real.log('a') == [['rc=0']], 'control: a normal stop')
    stuck = real.paused_manual_scrub('a')
    real.say('a', 'a1')
    real.stop('a')  # its worker holds the host lock and waits for the stuck one
    until(lambda: held(real.raw / '.scrub.lock'), 'the worker of a does not scrub')
    for turn in range(3):
        for agent in 'bc':
            real.say(agent, f'{agent}{turn}')
            real.stop(agent)
        for agent in 'bc':
            until(lambda: real.has(real.raw, agent, f'{agent}{turn}'),
                  f'raw text of {agent} stays at the stop before {turn}')
    for agent in 'bc':
        until(lambda: real.log(agent), f'nobody is told about {agent}')
        for rc, reason in real.log(agent):
            assert rc == 'rc=1'
            assert re.fullmatch(r'not scrubbed: another scrub held \.scrub\.lock '
                                r'for the whole wait of [1-9]\d*s', reason)
        until(lambda: not held(real.raw / f'.stop-scrub-{agent}.lock'), 'the worker stays')
        assert not real.has(real.out, agent, agent)
    # The stuck one ends: the next stop scrubs all that was missed.
    real.kill(stuck)
    until(lambda: real.has(real.out, 'a', 'a1'), 'a is still stuck')
    for agent in 'bc':
        real.stop(agent)
        until(lambda: real.log(agent)[-1] == ['rc=0'], 'the next stop did not try again')
        assert (real.out / agent / 'live.jsonl').read_text() == (
            real.raw / agent / 'live.jsonl').read_text()


def waits_in_flock(shell):
    rows = subprocess.run(['ps', '-A', '-o', 'ppid=,comm='], capture_output=True, text=True,
                          check=True).stdout.splitlines()
    return any(row.split(None, 1)[0] == str(shell.pid) and row.endswith('flock') for row in rows)


def test_no_stop_is_lost_when_the_waiting_shell_was_killed(real):
    real.say('b', 'first')
    real.raw.mkdir(mode=0o700)
    with open(real.raw / '.scrub.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        shell = real.worker('b')
        until(lambda: real.has(real.raw, 'b', 'first') and held(real.raw / '.scrub.lock')
              and waits_in_flock(shell), 'the worker does not wait')
        os.kill(shell.pid, signal.SIGKILL)  # the shell alone: its flock lives on
        shell.wait()
        real.say('b', 'last')
        later = real.worker('b')
        until(lambda: waits_in_flock(later) or later.poll() is not None, 'no later worker')
        assert later.poll() is None, 'the last stop left its work to a dead worker'
    until(lambda: real.has(real.out, 'b', 'last'), 'the last stop was lost')
    assert later.wait(timeout=20) == 0


def test_a_killed_holder_frees_the_host_lock(real):
    real.say('a', 'a0')
    real.stop('a')
    until(lambda: real.log('a') == [['rc=0']], 'control: a normal stop')
    real.paused_manual_scrub('a')
    real.say('a', 'a1')
    holder = real.worker('a')
    until(lambda: held(real.raw / '.scrub.lock'), 'the worker of a does not scrub')
    real.say('b', 'b0')
    waiting = real.worker('b')
    until(lambda: waits_in_flock(waiting), 'b does not wait')
    assert not real.has(real.out, 'b', 'b0')
    real.kill(holder)
    assert waiting.wait(timeout=30) == 0
    assert real.log('b') == [['rc=0']] and real.has(real.out, 'b', 'b0')


def test_two_agents_that_stop_together_are_both_scrubbed(real):
    for turn in range(3):
        for agent in 'ab':
            real.say(agent, f'{agent}{turn}')
        workers = [real.worker(agent) for agent in 'ab']
        assert [worker.wait(timeout=30) for worker in workers] == [0, 0]
        for agent in 'ab':
            assert real.has(real.out, agent, f'{agent}{turn}')
            assert real.log(agent) == [['rc=0']] * (turn + 1)


def test_an_unusable_wait_limit_is_a_logged_failure_after_the_capture(real):
    real.env['ST_HISTORY_SCRUB_WAIT'] = 'soon'
    real.say('a', 'a0')
    assert real.worker('a').wait(timeout=20) == 1
    assert real.log('a') == [['rc=1']]
    assert real.has(real.raw, 'a', 'a0') and not real.has(real.out, 'a', 'a0')
