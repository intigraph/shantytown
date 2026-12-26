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


def detector(tmp_path, *, jobs='2', pytest_command=None, **phase_env):
    # Nested controls must not inherit the CI producer's phase or artifact path.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('ORDERCHECK_')}
    env.update(ORDERCHECK_ROOT=str(tmp_path), ORDERCHECK_TESTS='.',
               ORDERCHECK_JOBS=jobs)
    env.update(phase_env)
    env['PYTEST'] = pytest_command or f'{sys.executable} -m pytest --timeout=10 --timeout-method=thread'
    return subprocess.run(['bash', str(DETECTOR)], env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45)


@pytest.mark.parametrize('outer_phase', ['whole', 'alone', 'compare'])
def test_parallel_files_keep_separate_interpreters(tmp_path, monkeypatch, outer_phase):
    monkeypatch.setenv('ORDERCHECK_PHASE', outer_phase)
    monkeypatch.setenv('ORDERCHECK_SHARDS', '4')
    monkeypatch.setenv('ORDERCHECK_SHARD', '3')
    outer_results = tmp_path / 'outer-results'
    monkeypatch.setenv('ORDERCHECK_OUTDIR', str(outer_results))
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
    assert not outer_results.exists()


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


def test_split_results_require_every_file_exactly_once(tmp_path):
    for name in ('a', 'b', 'c'):
        (tmp_path / f'test_{name}.py').write_text('def test_clean(): pass\n')
    fake = tmp_path / 'fake.py'
    fake.write_text('print("1 passed in 0.01s")\n')
    results = tmp_path / 'results'
    options = dict(pytest_command=f'{sys.executable} {fake}',
                   ORDERCHECK_OUTDIR=str(results), ORDERCHECK_SHARDS='2')
    assert detector(tmp_path, ORDERCHECK_PHASE='whole', **options).returncode == 0
    assert detector(tmp_path, ORDERCHECK_PHASE='alone', ORDERCHECK_SHARD='0',
                    **options).returncode == 0
    missing = detector(tmp_path, ORDERCHECK_PHASE='compare', **options)
    assert missing.returncode == 2, missing.stdout
    assert 'missing alone shard 1' in missing.stdout
    assert detector(tmp_path, ORDERCHECK_PHASE='alone', ORDERCHECK_SHARD='1',
                    **options).returncode == 0
    complete = detector(tmp_path, ORDERCHECK_PHASE='compare', **options)
    assert complete.returncode == 0, complete.stdout
    assert 'ORDER-INDEPENDENT' in complete.stdout
    coverage = results / 'alone-1.files'
    coverage.write_text(coverage.read_text() + './test_a.py\n')
    duplicate = detector(tmp_path, ORDERCHECK_PHASE='compare', **options)
    assert duplicate.returncode == 2, duplicate.stdout
    assert 'incomplete or duplicated' in duplicate.stdout


@pytest.mark.parametrize('producer', ['order-whole', 'order-alone'])
def test_order_results_survive_next_day_retry(producer):
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    upload = next(step for step in jobs[producer]['steps']
                  if step.get('uses', '').startswith('actions/upload-artifact@'))
    assert upload['with']['retention-days'] > 1


def test_required_comparison_rejects_failed_producers():
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    compare = jobs['order-independence']
    assert set(compare['needs']) == {'order-whole', 'order-alone'}
    assert compare['if'] == '${{ !cancelled() }}'
    gate = next(step for step in compare['steps'] if step.get('name') == 'Require complete producers')
    for whole, alone, expected in [('success', 'success', 0), ('failure', 'success', 1),
                                    ('success', 'cancelled', 1), ('skipped', 'skipped', 1)]:
        result = subprocess.run(['bash', '-c', gate['run']],
                                env=dict(os.environ, WHOLE_RESULT=whole, ALONE_RESULT=alone))
        assert result.returncode == expected


def _order_independence_outcome(run_cancelled, whole, alone):
    """What the aggregate concludes: the job condition, then the producer gate."""
    jobs = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']
    compare = jobs['order-independence']
    condition = compare['if'].removeprefix('${{').removesuffix('}}').strip()
    runs = eval(condition.replace('!', 'not '), {'__builtins__': {}},
                {'cancelled': lambda: run_cancelled, 'always': lambda: True})
    if not runs:
        return 'skipped'
    gate = next(step for step in compare['steps'] if step.get('name') == 'Require complete producers')
    result = subprocess.run(['bash', '-c', gate['run']],
                            env=dict(os.environ, WHOLE_RESULT=whole, ALONE_RESULT=alone))
    return 'success' if result.returncode == 0 else 'failure'


@pytest.mark.parametrize('run_cancelled,whole,alone,expected', [
    # A run a newer run on the same head cancelled: never a FAILURE check.
    (True, 'cancelled', 'cancelled', 'skipped'),
    # Fail closed in a run that was not cancelled.
    (False, 'failure', 'success', 'failure'),
    (False, 'success', 'cancelled', 'failure'),  # a producer that timed out
    (False, 'skipped', 'skipped', 'failure'),
    (False, 'success', 'success', 'success'),
])
def test_aggregate_skips_only_in_a_cancelled_run(run_cancelled, whole, alone, expected):
    assert _order_independence_outcome(run_cancelled, whole, alone) == expected

