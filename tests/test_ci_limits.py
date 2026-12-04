"""The CI bounds and detector must fail visibly rather than accepting partial runs."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DETECTOR = ROOT / 'scripts/check-test-order-independence.sh'


def test_every_workflow_job_has_a_wall_clock_limit():
    for path in (ROOT / '.github/workflows').glob('*.yml'):
        for name, job in yaml.safe_load(path.read_text())['jobs'].items():
            assert 0 < job['timeout-minutes'] <= 45, (path, name)


def detector(tmp_path, *, jobs='2', pytest_command=None):
    env = dict(os.environ, ORDERCHECK_ROOT=str(tmp_path), ORDERCHECK_TESTS='.',
               ORDERCHECK_JOBS=jobs)
    env['PYTEST'] = pytest_command or f'{sys.executable} -m pytest --timeout=10 --timeout-method=thread'
    return subprocess.run(['bash', str(DETECTOR)], env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45)


def test_parallel_files_keep_separate_interpreters(tmp_path):
    # Each module poisons sys.modules at import. Sharing an interpreter fails;
    # no mutable on-disk state is needed to prove the isolation boundary.
    for name in ('a', 'b'):
        (tmp_path / f'test_{name}.py').write_text(
            'import sys\n'
            'was_present = "isolation_marker" in sys.modules\n'
            'sys.modules["isolation_marker"] = True\n'
            'def test_isolated(): assert not was_present\n')
    result = detector(tmp_path)
    assert result.returncode == 1, result.stdout
    assert 'INDUCED' in result.stdout
    assert '2/2 files run (2 parallel interpreters)' in result.stdout


@pytest.mark.parametrize('jobs', ['0', '-1', 'auto'])
def test_invalid_parallelism_cannot_report_green(tmp_path, jobs):
    result = detector(tmp_path, jobs=jobs)
    assert result.returncode == 2
    assert 'CANNOT TELL' in result.stdout


def test_incomplete_file_run_cannot_report_green(tmp_path):
    (tmp_path / 'test_one.py').write_text('def test_ok(): pass\n')
    fake = tmp_path / 'fake.py'
    fake.write_text('import sys\n'
                    'if sys.argv[-1] == ".": print("1 passed in 0.01s")\n'
                    'else: print("interrupted"); sys.exit(2)\n')
    result = detector(tmp_path, pytest_command=f'{sys.executable} {fake}')
    assert result.returncode == 2, result.stdout
    assert 'CANNOT TELL' in result.stdout


def test_timeout_names_hung_test_and_fails(tmp_path):
    (tmp_path / 'test_hang.py').write_text(
        'import time\ndef test_hang_control(): time.sleep(30)\n')
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '--timeout=1', '--timeout-method=thread',
         str(tmp_path / 'test_hang.py')], cwd=tmp_path, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
    assert result.returncode != 0
    assert 'Timeout' in result.stdout
    assert 'test_hang_control' in result.stdout


def test_aborted_whole_run_preserves_timeout_test_name(tmp_path):
    fake = tmp_path / 'fake.py'
    fake.write_text('print("Timeout in test_slow_control")\n'
                    'print("stack frame\\n" * 30)\n'
                    'raise SystemExit(1)\n')
    result = detector(tmp_path, pytest_command=f'{sys.executable} {fake}')
    assert result.returncode == 2
    assert 'Timeout in test_slow_control' in result.stdout
