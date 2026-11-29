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
