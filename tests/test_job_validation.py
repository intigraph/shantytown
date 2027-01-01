import os
import signal
import subprocess
import time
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
    # Not the whole stat_result: reading the hook below moves its st_atime
    # (whole seconds), so a read in a later second than the write would fail.
    before = instructions.read_bytes(), hooks.stat().st_mtime_ns, hooks.stat().st_mode, hooks.read_bytes()
    check = ('from pathlib import Path; '
             'assert Path("AGENTS.md").read_text() == "# Source instructions\\n"; '
             'assert not Path(".codex/hooks.json").exists(); '
             'assert Path("source.py").read_text() == "answer = 42\\n"')
    assert validate(repo, [sys.executable, '-c', check]) == 0
    assert before == (instructions.read_bytes(), hooks.stat().st_mtime_ns, hooks.stat().st_mode,
                      hooks.read_bytes())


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


def collection_repo(repo, *, broken=False):
    (repo / 'pyproject.toml').write_text(
        '[tool.shantytown.validation]\nprepare = ". ./prepare.sh"\n')
    (repo / 'requirements.txt').write_text('example.tools==1.2.3\n')
    (repo / 'prepare.sh').write_text(
        'mkdir -p .collections/ansible_collections/example/tools\n'
        'cp requirements.txt .collections/ansible_collections/example/tools/version\n'
        'export ANSIBLE_COLLECTIONS_PATH="$PWD/.collections"\n'
        + ('exit 7\n' if broken else ''))
    (repo / 'check.py').write_text(
        'import os\nfrom pathlib import Path\n'
        'root = Path(os.environ["ANSIBLE_COLLECTIONS_PATH"])\n'
        'assert root == Path.cwd() / ".collections"\n'
        'assert (root / "ansible_collections/example/tools/version").read_text() == '
        'Path("requirements.txt").read_text()\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'declare pinned check dependencies')
    return [sys.executable, 'check.py']


def test_repository_preparation_exports_pinned_collections(repo, monkeypatch):
    monkeypatch.delenv('ANSIBLE_COLLECTIONS_PATH', raising=False)
    command = collection_repo(repo)
    assert validate(repo, command) == 0
    assert not (repo / '.collections').exists()


def test_failed_preparation_cannot_pass_validation(repo):
    command = collection_repo(repo, broken=True)
    assert validate(repo, command) == 7


def test_preparation_repeated_for_base_checkout(repo, capfd):
    command = collection_repo(repo)
    commit_test(repo, 'def test_shared():\n    assert False\n')
    git(repo, 'branch', 'target')
    (repo / 'requirements.txt').write_text('example.tools==2.0.0\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'update pinned dependency')
    wrapper = [sys.executable, '-c',
               'import subprocess, sys; subprocess.run([sys.executable, "check.py"], check=True); '
               'subprocess.run([sys.executable, "-m", "pytest", "-q"], check=True)']
    assert validate(repo, wrapper, base_ref='target') == 0
    assert 'pre-existing on base: test_example.py::test_shared' in capfd.readouterr().out


def test_preparation_cannot_skip_checks_with_successful_exit(repo):
    with pytest.raises(Refused, match='preparation did not export'):
        validate(repo, [sys.executable, '-c', 'raise SystemExit(9)'], prepare='exit 0')


@pytest.mark.parametrize('value', ['42', '""', '[]'])
def test_invalid_preparation_is_refused(repo, value):
    (repo / 'pyproject.toml').write_text('[tool.shantytown.validation]\nprepare = ' + value + '\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'invalid preparation')
    with pytest.raises(Refused, match='nonempty shell command'):
        validate(repo, [sys.executable, '-c', 'pass'])


def test_explicit_preparation_overrides_repository_default(repo):
    command = collection_repo(repo, broken=True)
    assert validate(repo, command, prepare='eval "$(sed \'/exit 7/d\' prepare.sh)"') == 0


def test_inherited_collection_path_reaches_checks(repo, monkeypatch, tmp_path):
    monkeypatch.setenv('ANSIBLE_COLLECTIONS_PATH', str(tmp_path))
    assert validate(repo, [sys.executable, '-c',
                          'import os, pathlib; assert pathlib.Path(os.environ["ANSIBLE_COLLECTIONS_PATH"]).is_dir()']) == 0


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _gone_within(pid, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def sleeper_pidfile(tmp_path_factory):
    """A pid file outside the clone, and teardown that never leaves a sleeper behind."""
    path = tmp_path_factory.mktemp('sleeper') / 'child.pid'
    yield path
    if path.exists() and _alive(pid := int(path.read_text())):
        os.kill(pid, signal.SIGKILL)


def sleeping_tree(pidfile):
    # The grandchild is what survived before: subprocess.run(timeout=...) ends
    # only the direct child, and the scratch clone was then deleted under it.
    script = ('import subprocess, sys, time\n'
              'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
              f'open({str(pidfile)!r}, "w").write(str(child.pid))\n'
              'time.sleep(60)\n')
    return [sys.executable, '-c', script]


def wait_for(path, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not path.exists():
        time.sleep(0.05)


def test_limit_ends_whole_process_tree_before_scratch_is_removed(repo, sleeper_pidfile):
    # Before the fix this raised a bare TimeoutExpired; the outcome under test
    # here is only what is left running and on disk.
    with pytest.raises((subprocess.TimeoutExpired, Refused)):
        validate(repo, sleeping_tree(sleeper_pidfile), timeout=2)
    assert sleeper_pidfile.exists(), 'the check never started its child'
    assert _gone_within(int(sleeper_pidfile.read_text())), 'a check process outlived the limit'
    assert not list((repo / '.work').glob('validation-*'))


def test_limit_reached_is_distinct_and_names_how_to_raise_it(repo, sleeper_pidfile, monkeypatch, capsys):
    from shantytown import job_validation
    with pytest.raises(job_validation.LimitReached, match=r'limit reached.*2 seconds') as raised:
        validate(repo, sleeping_tree(sleeper_pidfile), timeout=2)
    assert '--timeout' in str(raised.value)
    assert 'UNKNOWN' not in str(raised.value)
    monkeypatch.chdir(repo)
    assert job_validation.main(['--timeout', '2', '--', *sleeping_tree(sleeper_pidfile)]) == job_validation.LIMIT_EXIT
    err = capsys.readouterr().err
    assert 'limit reached' in err and '--timeout' in err


def test_cut_pytest_run_reports_no_failure_ids(repo, capfd):
    from shantytown import job_validation
    commit_test(repo, 'import time\n\ndef test_a_fails():\n    assert False\n\n'
                      'def test_b_slow():\n    time.sleep(60)\n')
    git(repo, 'branch', 'target')
    with pytest.raises(job_validation.LimitReached):
        validate(repo, pytest_command() + ['-p', 'no:timeout'], base_ref='target', timeout=4)
    out = capfd.readouterr().out
    assert 'test_a_fails' not in out
    assert 'pre-existing' not in out


def test_repository_declares_its_own_limit(repo, monkeypatch):
    from shantytown import job_validation
    seen = []
    original = job_validation._run_bounded

    def record(command, *, timeout, **kwargs):
        seen.append(timeout)
        return original(command, timeout=timeout, **kwargs)

    monkeypatch.setattr(job_validation, '_run_bounded', record)
    (repo / 'pyproject.toml').write_text('[tool.shantytown.validation]\ntimeout = 1234\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'declare limit')
    assert validate(repo, [sys.executable, '-c', 'pass']) == 0
    assert seen == [1234]
    seen.clear()
    assert validate(repo, [sys.executable, '-c', 'pass'], timeout=7) == 0
    assert seen == [7]


@pytest.mark.parametrize('value', ['0', '-5', '"soon"', 'true'])
def test_invalid_repository_limit_is_refused(repo, value):
    (repo / 'pyproject.toml').write_text(f'[tool.shantytown.validation]\ntimeout = {value}\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'bad limit')
    with pytest.raises(Refused, match='timeout'):
        validate(repo, [sys.executable, '-c', 'pass'])


def test_default_limit_fits_a_complete_suite():
    from shantytown import job_validation
    # Complete suites measured 1027 s and 1346 s with 8 workers on a shared
    # laptop; 900 s cut them at about 93%.
    assert job_validation.DEFAULT_TIMEOUT >= 2 * 1346


def printing(text, status=0):
    """A synthetic check command that prints a runner's output and exits."""
    return [sys.executable, '-c', f'import sys; print({text!r}); sys.exit({status})']


# Each runner's own wording of "the test never ran", exiting 0 the way the
# Godot run that published untested code did.
NO_TEST_OUTPUT = [
    ("Godot 'Parse Error'",
     'SCRIPT ERROR: Parse Error: Unexpected "Indent" in class body.\n'
     '   at: GDScript::reload (res://test/test_battle.gd:12)'),
    ("Godot 'Failed to load script'",
     'ERROR: Failed to load script "res://test/test_battle.gd" with error "Parse error".'),
    ('Python compile error',
     '  File "test_battle.py", line 3\n    def broken(:\n               ^\nSyntaxError: invalid syntax'),
    ("unittest 'Ran 0 tests'", '\n----------------------------------------------------------------------\n'
                               'Ran 0 tests in 0.000s\n\nNO TESTS RAN'),
    ("go 'no test files'", '?   \texample.com/battle\t[no test files]'),
    ("go 'no tests to run'", 'testing: warning: no tests to run\nPASS\nok  \texample.com/battle\t0.002s'),
    # `cargo test <filter>` whose filter matched nothing, in the unit, integration
    # and doc-test targets alike.
    ("cargo 'running 0 tests'",
     '     Running unittests src/lib.rs (target/debug/deps/battle-1a2b)\n\nrunning 0 tests\n\n'
     'test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 12 filtered out; finished in 0.00s\n\n'
     '   Doc-tests battle\n\nrunning 0 tests\n\n'
     'test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s'),
]


@pytest.mark.parametrize('signature,output', NO_TEST_OUTPUT, ids=[s for s, _ in NO_TEST_OUTPUT])
def test_focused_run_that_ran_no_test_is_refused_and_names_it(repo, signature, output):
    command = printing(output)
    # Unfocused validation keeps judging by exit status alone, which is what
    # reported these runs verified.
    assert validate(repo, command) == 0
    with pytest.raises(Refused, match='focused validation refused') as refused:
        validate(repo, command, focused=True)
    assert signature in str(refused.value)
    assert 'ran no test' in str(refused.value)


def test_focused_godot_parse_failure_is_refused_through_main(repo, monkeypatch, capsys):
    from shantytown import job_validation
    published = []
    original = job_validation.subprocess.run

    def run(argv, **kwargs):
        if argv[:2] == ['st', 'agent']:
            published.append(argv)
            return subprocess.CompletedProcess(argv, 0)
        return original(argv, **kwargs)

    monkeypatch.setattr(job_validation.subprocess, 'run', run)
    monkeypatch.chdir(repo)
    command = printing('SCRIPT ERROR: Parse Error: Expected end of statement after expression.')
    assert job_validation.main(['--focused', '--', *command]) == 2
    assert "Godot 'Parse Error'" in capsys.readouterr().err
    assert published == []
    # The same command with a test that ran still publishes, unchanged.
    assert job_validation.main(['--focused', '--', *printing('1 test passed')]) == 0
    assert published == [['st', 'agent', 'spawn', '--publish', '--head', git(repo, 'rev-parse', 'HEAD')]]


def test_focused_pytest_that_collected_nothing_is_refused(repo, capfd):
    # Exit 5 is red already and stays the run's own status; the note says why.
    assert validate(repo, pytest_command(), focused=True) == 5
    assert 'pytest exit 5 (no tests collected)' in capfd.readouterr().err


def test_focused_pytest_hidden_exit_5_is_still_refused(repo):
    # A wrapper that swallows pytest's status cannot turn "nothing collected" green.
    command = [sys.executable, '-c',
               'import subprocess, sys; subprocess.run([sys.executable, "-m", "pytest", "-q"])']
    with pytest.raises(Refused, match='UNKNOWN'):
        validate(repo, command)
    with pytest.raises(Refused, match='pytest exit 5'):
        validate(repo, command, focused=True)


def test_focused_pytest_with_only_skipped_tests_is_refused(repo):
    commit_test(repo, 'import pytest\n\n@pytest.mark.skip\ndef test_later():\n    pass\n')
    with pytest.raises(Refused, match='pytest ran zero tests'):
        validate(repo, pytest_command(), focused=True)


def test_focused_runs_that_ran_tests_still_pass(repo, capfd):
    commit_test(repo, 'def test_ok():\n    pass\n')
    assert validate(repo, pytest_command(), focused=True) == 0
    assert '1 passed' in capfd.readouterr().out
    # go test ./... names packages without tests next to ones that ran.
    go = '?   \texample.com/assets\t[no test files]\nok  \texample.com/battle\t0.004s'
    assert validate(repo, printing(go), focused=True) == 0
    assert validate(repo, printing('All tests passed (3 assertions in 1 test case)'), focused=True) == 0
    # cargo prints "running 0 tests" for its doc-tests beside a target that ran.
    cargo = ('running 2 tests\ntest tests::wins ... ok\ntest tests::loses ... ok\n\n'
             'test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n\n'
             '   Doc-tests battle\n\nrunning 0 tests\n\n'
             'test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out')
    assert validate(repo, printing(cargo), focused=True) == 0


def test_focused_verbose_pytest_pass_whose_ids_name_a_signature_still_passes(repo, capfd):
    # `pytest -v` prints each test id, and this module's own ids name Godot's
    # wording; a pass that prints them is still a pass.
    commit_test(repo, 'import pytest\n\n'
                      '@pytest.mark.parametrize("name", ["Parse Error", "Failed to load script"])\n'
                      'def test_names(name):\n    pass\n')
    assert validate(repo, [sys.executable, '-m', 'pytest', '-v', '-p', 'no:cacheprovider'], focused=True) == 0
    out = capfd.readouterr().out
    assert 'test_names[Parse Error] PASSED' in out
    assert 'test_names[Failed to load script] PASSED' in out


def test_focused_failure_exit_status_is_kept(repo, capfd):
    assert validate(repo, printing('1 failed', status=3), focused=True) == 3
    # A failing run that also prints a signature keeps its own status, not the
    # refusal's 2, and the signature is named beside it.
    parse = 'SCRIPT ERROR: Parse Error: Unexpected "Indent" in class body.'
    assert validate(repo, printing(parse, status=3), focused=True) == 3
    assert "focused validation: Godot 'Parse Error'" in capfd.readouterr().err
