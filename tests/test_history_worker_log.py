"""Diagnostics are bounded even within one noisy capture, without pruning history."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import pytest

HELPER = Path(__file__).resolve().parents[1] / 'scripts/history_worker.py'
spec = importlib.util.spec_from_file_location('history_worker', HELPER)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def test_noisy_worker_keeps_latest_diagnostics_and_preserves_evidence(tmp_path):
    hook = tmp_path / 'hook'
    hook.write_text('#!/bin/sh\nexec python3 -c "import sys; '
                    'sys.stdout.buffer.write(b\'x\' * (6 * 1024 * 1024)); '
                    'print(\'LATEST\'); sys.exit(7)"\n')
    hook.chmod(0o700)
    archive = tmp_path / 'run.jsonl'
    archive.write_bytes(b'irreplaceable transcript')
    result = subprocess.run([sys.executable, str(HELPER), str(tmp_path), str(hook)],
                            capture_output=True, timeout=10)
    assert result.returncode == 7
    assert result.stdout == result.stderr == b''
    segments = [tmp_path / name for name in ('worker.log', 'worker.log.1')]
    assert all(p.stat().st_size <= worker.LIMIT for p in segments)
    assert sum(p.stat().st_size for p in segments) <= 2 * worker.LIMIT
    assert segments[0].read_bytes().endswith(b'LATEST\n')
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in segments)
    assert archive.read_bytes() == b'irreplaceable transcript'


def test_existing_oversized_log_is_bounded_on_first_append(tmp_path):
    log = tmp_path / 'worker.log'
    log.write_bytes(b'old' * 100)
    log.chmod(0o600)
    worker.append(tmp_path, b'new', limit=16)
    assert (tmp_path / 'worker.log.1').read_bytes() == (b'old' * 100)[-16:]
    assert log.read_bytes() == b'new'


@pytest.mark.parametrize('name', ['worker.log', 'worker.log.1', '.worker-log.lock'])
@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'public'])
def test_unsafe_diagnostic_leaves_are_preserved(tmp_path, name, kind):
    outside = tmp_path / 'evidence'
    outside.write_bytes(b'keep')
    outside.chmod(0o600)
    target = tmp_path / name
    if kind == 'symlink':
        target.symlink_to(outside)
    elif kind == 'hardlink':
        os.link(outside, target)
    else:
        target.write_bytes(b'keep')
        target.chmod(0o644)
    if name == 'worker.log.1':
        log = tmp_path / 'worker.log'
        log.write_bytes(b'full')
        log.chmod(0o600)
    with pytest.raises((OSError, ValueError)):
        worker.append(tmp_path, b'new', limit=4)
    assert outside.read_bytes() == b'keep'
    assert target.read_bytes() == b'keep'


def test_concurrent_writers_share_one_segment_budget(tmp_path):
    code = ('import runpy,sys; from pathlib import Path; '
            'm=runpy.run_path(sys.argv[1]); '
            '[m["append"](Path(sys.argv[2]), b"x" * 333, limit=1024) '
            'for _ in range(50)]')
    jobs = [subprocess.Popen([sys.executable, '-c', code, str(HELPER), str(tmp_path)])
            for _ in range(3)]
    try:
        assert [p.wait(timeout=10) for p in jobs] == [0, 0, 0]
    finally:
        for p in jobs:
            if p.poll() is None:
                p.kill()
            p.wait()
    assert all((tmp_path / n).stat().st_size <= 1024
               for n in ('worker.log', 'worker.log.1'))
