"""Stop returns while a scoped archive worker is still active."""
import fcntl
import os
from pathlib import Path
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
    # Three stops during the run become ONE further run, which sees their records.
    deadline = time.monotonic() + 4
    while len((raw / 'hook.log').read_text().splitlines()) < 2:
        assert time.monotonic() < deadline, 'overlapping stops were dropped'
        time.sleep(.02)
    with open(raw / '.stop-worker-tester.lock') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
        # Later stops of a waiting worker become one further run of it.
        for _ in range(3):
            command, env = stop('one', '--worker')
            late = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
            assert late.returncode == 0 and 'it will run once more' in late.stderr
        assert lines(raw / 'scrubbed') == []
    until(lambda: len(lines(raw / 'hook.log')) == 4, 'a waiting worker or a later stop was lost')
    assert sorted(lines(raw / 'scrubbed')) == ['one', 'one', 'three', 'two']
    assert sorted(lines(raw / 'captured')) == ['one', 'one', 'three', 'two']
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
