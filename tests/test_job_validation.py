import subprocess
import sys

import pytest

from shantytown.job_validation import validate
from shantytown.pr_preflight import Refused
from shantytown.tooling import BEGIN, END


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', 'test@example.com')
    git(tmp_path, 'config', 'user.name', 'Test')
    (tmp_path / 'AGENTS.md').write_text('# Source instructions\n')
    (tmp_path / 'source.py').write_text('answer = 42\n')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'initial')
    return tmp_path


def test_checks_see_source_instructions_and_no_projected_hooks(repo):
    instructions = repo / 'AGENTS.md'
    instructions.write_text(instructions.read_text() + f'\n\n{BEGIN}\n\n\nprojected\n{END}\n')
    kit = repo / '.codex'
    kit.mkdir()
    hooks = kit / 'hooks.json'
    hooks.write_text('{}\n')
    hooks.chmod(0o444)
    before = instructions.read_bytes(), hooks.stat(), hooks.read_bytes()
    check = ('from pathlib import Path; '
             'assert Path("AGENTS.md").read_text() == "# Source instructions\\n"; '
             'assert not Path(".codex/hooks.json").exists(); '
             'assert Path("source.py").read_text() == "answer = 42\\n"')
    assert validate(repo, [sys.executable, '-c', check]) == 0
    assert before == (instructions.read_bytes(), hooks.stat(), hooks.read_bytes())


def test_real_source_failure_remains_red(repo):
    assert validate(repo, [sys.executable, '-c', 'raise SystemExit(7)']) == 7


def test_uncommitted_source_is_not_silently_omitted(repo):
    (repo / 'source.py').write_text('broken\n')
    with pytest.raises(Refused, match='commit candidate'):
        validate(repo, [sys.executable, '-c', 'pass'])


def test_tracked_harness_source_still_checked(repo):
    kit = repo / '.codex'
    kit.mkdir()
    (kit / 'hooks.json').write_text('{"source": true}\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'tracked harness source')
    check = 'from pathlib import Path; assert "source" in Path(".codex/hooks.json").read_text()'
    assert validate(repo, [sys.executable, '-c', check]) == 0


def test_formatter_changes_do_not_count_as_clean_validation(repo):
    with pytest.raises(Refused, match='changed tracked source'):
        validate(repo, [sys.executable, '-c', 'from pathlib import Path; Path("source.py").write_text("fixed")'])
    assert (repo / 'source.py').read_text() == 'answer = 42\n'


def commit_test(repo, body):
    (repo / 'test_example.py').write_text(body)
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'test change')


def pytest_command():
    return [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider']


def test_shared_failure_is_publication_eligible_and_lists_exact_ids(repo, capfd):
    commit_test(repo, 'def test_shared():\n    assert False\n\ndef test_other():\n    pass\n')
    git(repo, 'branch', 'target')
    commit_test(repo, 'def test_shared():\n    assert False\n\ndef test_other():\n    assert True\n')
    assert validate(repo, pytest_command(), base_ref='target') == 0
    output = capfd.readouterr().out
    assert 'pre-existing on base: test_example.py::test_shared' in output
    assert 'publication eligible' in output
    assert '1 deselected' in output


def test_new_failure_blocks_even_alongside_shared_failure(repo, capfd):
    commit_test(repo, 'def test_shared():\n    assert False\n\ndef test_new():\n    pass\n')
    git(repo, 'branch', 'target')
    commit_test(repo, 'def test_shared():\n    assert False\n\ndef test_new():\n    assert False\n')
    with pytest.raises(Refused, match='new failures'):
        validate(repo, pytest_command(), base_ref='target')
    assert 'new failure: test_example.py::test_new' in capfd.readouterr().out


def test_base_cannot_start_is_unknown(repo):
    git(repo, 'branch', 'target')
    commit_test(repo, 'def test_added():\n    assert False\n')
    with pytest.raises(Refused, match='UNKNOWN'):
        validate(repo, pytest_command(), base_ref='target')


def test_skipped_on_base_does_not_prove_preexisting(repo):
    commit_test(repo, 'import pytest\n@pytest.mark.skip\ndef test_shared():\n    assert False\n')
    git(repo, 'branch', 'target')
    commit_test(repo, 'def test_shared():\n    assert False\n')
    with pytest.raises(Refused, match='UNKNOWN'):
        validate(repo, pytest_command(), base_ref='target')


def test_shared_test_does_not_excuse_other_check_failure(repo):
    commit_test(repo, 'def test_shared():\n    assert False\n')
    git(repo, 'branch', 'target')
    command = [sys.executable, '-c',
               'import subprocess, sys; subprocess.run([sys.executable, "-m", "pytest", "-q"]); sys.exit(7)']
    assert validate(repo, command, base_ref='target') == 7


def test_base_timeout_stays_unknown(repo, monkeypatch):
    commit_test(repo, 'def test_shared():\n    assert False\n')
    git(repo, 'branch', 'target')
    from shantytown import job_validation
    original = job_validation._run_checks

    def timeout_base(command, checkout, scratch, **kwargs):
        if kwargs.get('ids'):
            raise subprocess.TimeoutExpired(command, 1)
        return original(command, checkout, scratch, **kwargs)

    monkeypatch.setattr(job_validation, '_run_checks', timeout_base)
    with pytest.raises(subprocess.TimeoutExpired):
        validate(repo, pytest_command(), base_ref='target')


def test_comparison_uses_merge_base_not_target_tip(repo):
    commit_test(repo, 'def test_shared():\n    assert False\n')
    git(repo, 'branch', 'target')
    candidate = git(repo, 'branch', '--show-current')
    git(repo, 'checkout', '-q', 'target')
    commit_test(repo, 'def test_shared():\n    pass\n')
    git(repo, 'checkout', '-q', candidate)
    (repo / 'source.py').write_text('answer = 43\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'candidate')
    assert validate(repo, pytest_command(), base_ref='target') == 0


def test_missing_base_ref_does_not_excuse_failures(repo):
    commit_test(repo, 'def test_shared():\n    assert False\n')
    with pytest.raises(Refused, match='UNKNOWN'):
        validate(repo, pytest_command())


def test_base_process_start_error_maps_to_unknown_exit(repo, monkeypatch, capsys):
    from shantytown import job_validation
    def unavailable(*args, **kwargs):
        raise OSError('base runner unavailable')
    monkeypatch.setattr(job_validation, 'validate', unavailable)
    assert job_validation.main(['--base-ref', 'target', '--', 'pytest']) == 2
    assert 'validation unproved' in capsys.readouterr().err


def test_base_failure_superset_is_publication_eligible(repo, capfd):
    commit_test(repo, 'def test_shared():\n    assert False\n\ndef test_fixed():\n    assert False\n')
    git(repo, 'branch', 'target')
    commit_test(repo, 'def test_shared():\n    assert False\n\ndef test_fixed():\n    pass\n')
    assert validate(repo, pytest_command(), base_ref='target') == 0
    output = capfd.readouterr().out
    assert 'pre-existing on base: test_example.py::test_shared' in output
    assert 'publication eligible' in output
