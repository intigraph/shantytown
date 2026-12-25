"""Exercise the fresh-install name check through its public script.

The planted names below are invented; no deployment's list lives here.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'check-fresh-install-names.py'
DENYLIST = 'host: planted-host\\.example\norg: plantedorg/\nitem: \\bzz-[0-9a-z]{4}\\b\nplainname\n'


def run(*args, **settings):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('ST_NAME_', 'ST_FRESH_'))}
    env.update(settings)
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env,
                          capture_output=True, text=True, timeout=600)


def plant(tree):
    package = tree / 'package' / 'shantytown'
    package.mkdir(parents=True)
    (package / 'cli.py').write_text(
        'URL = "https://planted-host.example/api"\n'
        '# see zz-ab12 for why\n'
        'HELP = "fixed in zz-cd34"\n')
    (tree / 'shipped' / 'skills').mkdir(parents=True)
    (tree / 'shipped' / 'skills' / 'SKILL.md').write_text('# clone plantedorg/tools\nplainname\n')
    (tree / 'output').mkdir()
    (tree / 'output' / 'clean.txt').write_text('nothing private here\n')
    return tree


def test_empty_denylist_is_explicit_skip(tmp_path):
    result = run('--installed', str(plant(tmp_path)))
    assert result.returncode == 0
    assert 'SKIP:' in result.stdout


def test_planted_names_fail_with_classes_and_no_echo(tmp_path):
    result = run('--installed', str(plant(tmp_path)), '--summary', ST_NAME_DENYLIST=DENYLIST)
    assert result.returncode == 1
    rows = [line.split('\t') for line in result.stdout.splitlines() if not line.startswith(('summary', 'Fresh'))]
    assert rows == [
        ['package/shantytown', 'package/shantytown/cli.py:1', 'host'],
        ['package/shantytown', 'package/shantytown/cli.py:3', 'item'],
        ['shipped/skills', 'shipped/skills/SKILL.md:1', 'org'],
        ['shipped/skills', 'shipped/skills/SKILL.md:2', 'name'],
    ]
    # The item id in a source comment is out of scope; the one in visible text is not.
    assert 'cli.py:2' not in result.stdout
    assert 'summary\tpackage/shantytown\thost\t1' in result.stdout
    assert 'planted-host' not in result.stdout and 'plantedorg' not in result.stdout
    assert 'Fresh-install names: 4 matches, baseline 0' in result.stdout


def test_baseline_lets_known_matches_land_and_refuses_one_more(tmp_path):
    tree = plant(tmp_path)
    assert run('--installed', str(tree), '--baseline', '4', ST_NAME_DENYLIST=DENYLIST).returncode == 0
    assert run('--installed', str(tree), ST_FRESH_INSTALL_BASELINE='4', ST_NAME_DENYLIST=DENYLIST).returncode == 0
    (tree / 'output' / 'clean.txt').write_text('planted-host.example\n')
    result = run('--installed', str(tree), '--baseline', '4', ST_NAME_DENYLIST=DENYLIST)
    assert result.returncode == 1
    assert 'output/clean.txt:1\thost' in result.stdout


def test_lower_count_than_baseline_says_so(tmp_path):
    result = run('--installed', str(plant(tmp_path)), '--baseline', '9', ST_NAME_DENYLIST=DENYLIST)
    assert result.returncode == 0
    assert 'lower the baseline to 4' in result.stdout


def test_invalid_configuration_fails_without_echo(tmp_path):
    result = run('--installed', str(tmp_path), ST_NAME_DENYLIST='secret-name(')
    assert result.returncode == 2
    assert 'secret-name' not in result.stdout + result.stderr
    assert run('--installed', str(tmp_path), '--baseline', 'x', ST_NAME_DENYLIST='a').returncode == 2


def test_path_names_match(tmp_path):
    (tmp_path / 'shipped' / 'planted-host.example').mkdir(parents=True)
    (tmp_path / 'shipped' / 'planted-host.example' / 'README').write_text('ok\n')
    result = run('--installed', str(tmp_path), ST_NAME_DENYLIST=DENYLIST)
    assert result.returncode == 1
    assert 'shipped/planted-host.example/README:0\thost' in result.stdout


@pytest.mark.skipif(shutil.which('git') is None, reason='needs git to copy tracked files')
def test_real_fresh_install_finds_a_name_planted_in_help(tmp_path):
    # The end-to-end path: a copy of this checkout with one invented name in
    # a shipped help text must fail, so a clean result means the install was
    # actually searched.
    source = tmp_path / 'source'
    tracked = subprocess.check_output(['git', 'ls-files', '-z', '--', 'shantytown', 'pyproject.toml',
                                       'README.md', 'LICENSE', 'skills'], cwd=ROOT).split(b'\0')
    for raw in filter(None, tracked):
        name = os.fsdecode(raw)
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / name).is_symlink():
            target.symlink_to(os.readlink(ROOT / name))
        else:
            shutil.copy2(ROOT / name, target)
    primer = source / 'shantytown' / 'primer.md'
    primer.write_text(primer.read_text() + '\nAsk planted-host.example for help.\n')
    result = run('--source', str(source), '--keep', str(tmp_path / 'kept'),
                 ST_NAME_DENYLIST='host: planted-host\\.example\n')
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'package/shantytown\tpackage/shantytown/primer.md:' in result.stdout
    kept = tmp_path / 'kept' / 'scan'
    assert (kept / 'output' / 'st-help.txt').read_text().startswith('exit 0')
    assert (kept / 'generated' / '.shanty' / 'shantytown.toml').is_file()
