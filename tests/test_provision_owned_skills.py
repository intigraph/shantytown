"""Projection must leave repository-owned runtime skill source writable."""
import subprocess

import pytest

from shantytown import provision as P


def git(ws, *args):
    return subprocess.run(['git', '-C', str(ws), *args], check=True,
                          capture_output=True, text=True).stdout


def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.name', 'Fixture')
    git(tmp_path, 'config', 'user.email', 'fixture@example.invalid')
    source = tmp_path / 'skills/example/SKILL.md'
    source.parent.mkdir(parents=True)
    source.write_text('canonical source\n')
    return tmp_path


@pytest.mark.parametrize('runtime', ['.agents', '.claude'])
def test_repo_owned_skill_is_not_replaced_and_can_be_regenerated(tmp_path, runtime):
    ws = repo(tmp_path)
    owned = ws / runtime / 'skills/example/SKILL.md'
    owned.parent.mkdir(parents=True)
    owned.write_text('repository-owned generated skill\n')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'owned skill fixture')
    before = owned.read_bytes(), owned.stat().st_mode
    P.link_skills(ws)
    assert not owned.parent.is_symlink()
    assert (owned.read_bytes(), owned.stat().st_mode) == before
    assert git(ws, 'status', '--porcelain', '--untracked-files=no') == ''
    owned.write_text('regenerated repository source\n')
    assert git(ws, 'diff', '--', str(owned.relative_to(ws)))


def test_tracked_skill_directory_symlink_is_preserved(tmp_path):
    ws = repo(tmp_path)
    owned = ws / 'repo-skills/example/SKILL.md'
    owned.parent.mkdir(parents=True)
    owned.write_text('repository-owned skill\n')
    (ws / '.agents').mkdir()
    link = ws / '.agents/skills'
    link.symlink_to('../repo-skills')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'tracked ancestor fixture')
    before = owned.read_bytes()
    P.link_skills(ws)
    assert owned.read_bytes() == before
    assert not owned.parent.is_symlink()
    assert link.readlink().as_posix() == '../repo-skills'
    assert git(ws, 'status', '--porcelain', '--untracked-files=no') == ''


def test_untracked_copy_still_converges(tmp_path):
    ws = repo(tmp_path)
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'source fixture')
    copy = ws / '.agents/skills/example'
    copy.mkdir(parents=True)
    (copy / 'SKILL.md').write_text('stale projection\n')
    P.link_skills(ws)
    assert copy.is_symlink()
    assert (copy / 'SKILL.md').read_text() == 'canonical source\n'


def test_unreadable_git_ownership_never_authorizes_replacement(tmp_path, monkeypatch):
    ws = repo(tmp_path)
    copy = ws / '.agents/skills/example'
    copy.mkdir(parents=True)
    (copy / 'SKILL.md').write_text('preserve unknown owner\n')
    def failed(*args, **kwargs):
        return subprocess.CompletedProcess(args, 128, '', 'fatal: bad index')
    monkeypatch.setattr(subprocess, 'run', failed)
    P.link_skills(ws)
    assert not copy.is_symlink()
    assert (copy / 'SKILL.md').read_text() == 'preserve unknown owner\n'
