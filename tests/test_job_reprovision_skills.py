"""A job worktree provisioned once must provision again: st's own links are not a leak.

The skill links st projects into a job worktree point at the canonical skill
source, outside the worktree. The ownership guard resolved them, found the
target outside, and refused the whole host-wide `st ops provision` while any
job was live. These tests pin the repair and every guard it must keep.
"""
import errno
import json
import os
import subprocess

import pytest

from shantytown import cli, provision as P
from shantytown.files import FilesRegistry
from shantytown.protocols import Agent
from shantytown.workspace_kit import tracked
from test_tooling_manifest import kit  # noqa: F401

JOB = 'eph-task-abcdef'
RUNTIMES = ('.claude/skills', '.agents/skills')


def git(ws, *args):
    return subprocess.run(['git', '-C', str(ws), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def job(kit, tmp_path):  # noqa: F811
    root, ws, _config, data, _calls = kit
    source = tmp_path / 'canonical-skills/search'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text('# Search\n')
    data['skills'] = {'search': str(source)}
    git(ws, 'init', '-q')
    git(ws, 'config', 'user.name', 'Test')
    git(ws, 'config', 'user.email', 'test@example.com')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'base')
    return root, ws, source, Agent(name=JOB, harness='claude', workspace=str(ws))


@pytest.fixture
def data_skills(kit):  # noqa: F811
    return kit[3]['skills']


def links(ws):
    return {rt: ((ws / rt / 'search').readlink(), (ws / rt / 'search').lstat().st_ino)
            for rt in RUNTIMES}


def test_job_worktree_provisions_twice_and_keeps_its_links(job):
    root, ws, source, card = job
    P.provision(card, root)
    first = links(ws)
    assert all(target == source for target, _ in first.values())
    P.provision(card, root)
    assert links(ws) == first
    assert P.missing_kit(card, root) == []


def test_tracked_skill_destination_still_refuses(job):
    root, ws, _source, card = job
    owned = ws / '.claude/skills/search/SKILL.md'
    owned.parent.mkdir(parents=True)
    owned.write_text('repository skill\n')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'tracked skill')
    with pytest.raises(P.ProvisionError, match='repository-owned skill destination: search'):
        P.provision(card, root)
    assert owned.read_text() == 'repository skill\n'


def test_real_directory_in_place_of_link_still_refuses(job):
    root, ws, _source, card = job
    personal = ws / '.agents/skills/search'
    personal.mkdir(parents=True)
    (personal / 'SKILL.md').write_text('personal\n')
    with pytest.raises(P.ProvisionError, match='refusing to replace personal skill: search'):
        P.provision(card, root)
    assert (personal / 'SKILL.md').read_text() == 'personal\n'


def test_planted_link_outside_is_refused_and_never_written_through(job, tmp_path):
    root, ws, _source, card = job
    P.provision(card, root)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (elsewhere / 'SKILL.md').write_text('not the canonical source\n')
    link = ws / '.claude/skills/search'
    link.unlink()
    link.symlink_to(elsewhere)
    with pytest.raises(P.ProvisionError, match='skill destination leaves workspace: search'):
        P.provision(card, root)
    assert link.readlink() == elsewhere
    assert (elsewhere / 'SKILL.md').read_text() == 'not the canonical source\n'


def test_planted_link_to_tracked_source_inside_still_refuses(job):
    root, ws, _source, card = job
    P.provision(card, root)
    link = ws / '.agents/skills/search'
    link.unlink()
    link.symlink_to(ws / 'canonical/search')
    with pytest.raises(P.ProvisionError, match='repository-owned skill destination: search'):
        P.provision(card, root)
    assert (ws / 'canonical/search/SKILL.md').read_text() == '# Search\n'


def test_projection_exemption_is_exact(job, tmp_path):
    _root, ws, source, _card = job
    link = ws / 'link'
    link.symlink_to(source)
    assert tracked(ws, link, projection=source) is False
    with pytest.raises(ValueError, match='leaves workspace'):
        tracked(ws, link)
    with pytest.raises(ValueError, match='leaves workspace'):
        tracked(ws, link, projection=tmp_path / 'other')
    # The unresolved location is still checked: a path outside never passes.
    outside = tmp_path / 'outside-link'
    outside.symlink_to(source)
    with pytest.raises(ValueError, match='leaves workspace'):
        tracked(ws, outside, projection=source)


def run(root, *args):
    return cli.main(['--root', str(root), 'ops', 'provision', '--json', *args])


def test_host_provision_covers_crew_and_live_job_card(job, tmp_path, capsys):
    root, ws, _source, card = job
    (root / 'shantytown.toml').write_text(
        (root / 'shantytown.toml').read_text()
        + 'SHANTY_ONTO_NS = "https://example.test/ontology/"\n[host]\nname = "local"\n')
    crew_ws = tmp_path / 'crew-workspace'
    crew_ws.mkdir()
    registry = FilesRegistry(root / 'crew')
    registry.set(card)
    registry.set(Agent(name='zed', harness='claude', workspace=str(crew_ws)))
    for _ in range(2):
        assert run(root) == 0, capsys.readouterr().err
        names = [a['name'] for a in json.loads(capsys.readouterr().out)['agents']]
        assert names == [JOB, 'zed']


def test_refusal_names_the_card(job, tmp_path, capsys):
    root, ws, _source, card = job
    (root / 'shantytown.toml').write_text(
        (root / 'shantytown.toml').read_text()
        + 'SHANTY_ONTO_NS = "https://example.test/ontology/"\n[host]\nname = "local"\n')
    FilesRegistry(root / 'crew').set(card)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    link = ws / '.claude/skills/search'
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere)
    assert run(root) != 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert 'agents' not in receipt
    assert receipt['refused'] == {'name': JOB, 'reason': 'skill destination leaves workspace: search'}
    assert f'registration refused for {JOB}: skill destination leaves workspace: search' in output.err


def redirect_skills_dir(ws, tmp_path, entries):
    """Make .claude/skills itself a link to a directory outside the worktree."""
    outside = tmp_path / 'outside-skills'
    outside.mkdir()
    for name, target in entries.items():
        (outside / name).symlink_to(target)
    skills = ws / '.claude/skills'
    for child in skills.iterdir():
        child.unlink()
    skills.rmdir()
    skills.symlink_to(outside)
    return outside


def test_intermediate_link_outside_refuses_and_removes_nothing_outside(job, tmp_path):
    root, ws, source, card = job
    P.provision(card, root)
    retired_target = source.parent / 'old'
    retired_target.mkdir()
    (retired_target / 'SKILL.md').write_text('# Old\n')
    outside = redirect_skills_dir(ws, tmp_path, {'search': source, 'old': retired_target})
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'search': str(source), 'old': str(retired_target)}}) + '\n')
    with pytest.raises(P.ProvisionError, match='skill destination leaves workspace: search'):
        P.provision(card, root)
    assert (outside / 'old').is_symlink() and (outside / 'old').readlink() == retired_target
    assert (outside / 'search').readlink() == source
    assert (retired_target / 'SKILL.md').read_text() == '# Old\n'


def test_projection_exemption_requires_parent_inside(job, tmp_path):
    _root, ws, source, _card = job
    outside = tmp_path / 'outside-dir'
    outside.mkdir()
    (outside / 'search').symlink_to(source)
    (ws / 'via').symlink_to(outside)
    with pytest.raises(ValueError, match='leaves workspace'):
        tracked(ws, ws / 'via/search', projection=source)


def test_retired_link_loop_refuses_intermediate_link_outside(job, tmp_path, data_skills):
    root, ws, source, card = job
    P.provision(card, root)
    retired_target = source.parent / 'old'
    retired_target.mkdir()
    (retired_target / 'SKILL.md').write_text('# Old\n')
    # Only the retired loop runs: the manifest projects no skill into .claude.
    data_skills.clear()
    outside = redirect_skills_dir(ws, tmp_path, {'old': retired_target})
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'old': str(retired_target)}}) + '\n')
    with pytest.raises(P.ProvisionError, match='retired skill link leaves workspace: old'):
        P.provision(card, root)
    assert (outside / 'old').readlink() == retired_target


def test_forged_receipt_target_outside_canonical_source_is_refused(job, tmp_path):
    root, ws, source, card = job
    P.provision(card, root)
    forged = tmp_path / 'forged/old'
    forged.mkdir(parents=True)
    (forged / 'SKILL.md').write_text('# Forged\n')
    link = ws / '.claude/skills/old'
    link.symlink_to(forged)
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'search': str(source), 'old': str(forged)}}) + '\n')
    with pytest.raises(P.ProvisionError, match='retired skill link leaves workspace: old'):
        P.provision(card, root)
    assert link.readlink() == forged
    assert (forged / 'SKILL.md').read_text() == '# Forged\n'
    assert sorted(p.name for p in forged.parent.iterdir()) == ['old']


def test_retired_projection_under_canonical_source_is_retracted(job):
    root, ws, source, card = job
    retired_target = source.parent / 'old'
    retired_target.mkdir()
    (retired_target / 'SKILL.md').write_text('# Old\n')
    P.provision(card, root)
    for runtime in RUNTIMES:
        (ws / runtime / 'old').symlink_to(retired_target)
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'search': str(source), 'old': str(retired_target)}}) + '\n')
    P.provision(card, root)
    assert not any((ws / rt / 'old').is_symlink() for rt in RUNTIMES)
    assert (retired_target / 'SKILL.md').read_text() == '# Old\n'


def retired_skill(source, name='old'):
    target = source.parent / name
    target.mkdir()
    (target / 'SKILL.md').write_text(f'# {name}\n')
    return target


def test_retired_checks_refuse_redirected_dir_through_parent_check(job, tmp_path):
    # Skills are projected, so the roots are not empty and the receipt target
    # lies under a real root: the link resolves exactly to its projection and
    # only the check of its parent's real location can refuse it.
    root, ws, source, card = job
    old = retired_skill(source)
    P.provision(card, root)
    roots = {source.resolve().parent}
    link = ws / '.claude/skills/old'
    link.symlink_to(old)
    assert P._retired_checks(card, [link], {'old': str(old)}, roots) == [
        (link, False, link.parent.resolve())]
    link.unlink()
    outside = redirect_skills_dir(ws, tmp_path, {'search': source, 'old': old})
    with pytest.raises(P.ProvisionError, match='retired skill link leaves workspace: old'):
        P._retired_checks(card, [link], {'old': str(old)}, roots)
    assert (outside / 'old').readlink() == old


def snapshot(ws):
    state = {}
    for path in sorted(ws.rglob('*')):
        if '.git' in path.relative_to(ws).parts:
            continue
        if path.is_symlink():
            state[path] = ('link', path.readlink())
        elif path.is_file():
            state[path] = ('file', path.read_bytes())
        else:
            state[path] = ('dir',)
    return state


def test_second_retired_link_refusing_unlinks_none_and_writes_nothing(job, tmp_path):
    root, ws, source, card = job
    old = retired_skill(source)
    P.provision(card, root)
    first = ws / '.claude/skills/old'
    first.symlink_to(old)
    forged = tmp_path / 'forged/zz'
    forged.mkdir(parents=True)
    (forged / 'SKILL.md').write_text('# Forged\n')
    (ws / '.claude/skills/zz').symlink_to(forged)
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'search': str(source), 'old': str(old), 'zz': str(forged)}}) + '\n')
    before = snapshot(ws)
    with pytest.raises(P.ProvisionError, match='retired skill link leaves workspace: zz'):
        P.provision(card, root)
    assert snapshot(ws) == before
    assert first.readlink() == old


def test_retired_unlink_refuses_when_parent_moved_after_check(job, tmp_path, monkeypatch):
    root, ws, source, card = job
    old = retired_skill(source)
    P.provision(card, root)
    (ws / '.claude/skills/old').symlink_to(old)
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'search': str(source), 'old': str(old)}}) + '\n')
    real_symlink_to = P.Path.symlink_to
    last = ws / RUNTIMES[-1] / 'search'
    last.unlink()  # so provisioning writes it again, and the hook below runs
    state = {}

    def symlink_to(self, target, *args, **kwargs):
        real_symlink_to(self, target, *args, **kwargs)
        if self == last and not state:
            # After the last skill link and before the retired unlink: the
            # checked skills directory becomes a link outside the worktree.
            state['outside'] = redirect_skills_dir(ws, tmp_path, {'search': source, 'old': old})

    monkeypatch.setattr(P.Path, 'symlink_to', symlink_to)
    with pytest.raises(P.ProvisionError,
                       match='retired skill link parent changed before write: old'):
        P.provision(card, root)
    assert (state['outside'] / 'old').readlink() == old


def test_skill_link_replace_refuses_when_parent_moved_after_check(job, tmp_path, monkeypatch):
    root, ws, source, card = job
    P.provision(card, root)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    checked = ws / '.claude/skills/search'
    real_protected = P.protected
    state = {}

    def protected(card, path, projection=None):
        owned = real_protected(card, path, projection)
        if path == checked and not state:
            state['outside'] = redirect_skills_dir(ws, tmp_path, {'search': elsewhere})
        return owned

    monkeypatch.setattr(P, 'protected', protected)
    with pytest.raises(P.ProvisionError, match='skill link parent changed before write: search'):
        P.provision(card, root)
    assert (state['outside'] / 'search').readlink() == elsewhere
    assert sorted(p.name for p in state['outside'].iterdir()) == ['search']


def fail_ls_files(monkeypatch, fragment):
    import types
    from shantytown import workspace_kit
    real_run = subprocess.run

    def run(cmd, **kwargs):
        if 'ls-files' in cmd and any(fragment in str(arg) for arg in cmd):
            return subprocess.CompletedProcess(cmd, 128, b'', b'fatal: index unreadable')
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(workspace_kit, 'subprocess', types.SimpleNamespace(run=run))


def test_git_failure_on_skill_link_is_not_reported_as_leaving_workspace(job, monkeypatch):
    root, ws, _source, card = job
    P.provision(card, root)
    fail_ls_files(monkeypatch, 'skills/search')
    with pytest.raises(P.ProvisionError,
                       match='^cannot determine repository-owned kit paths: search$'):
        P.provision(card, root)


def test_git_failure_on_retired_link_is_not_reported_as_leaving_workspace(job, monkeypatch):
    root, ws, source, card = job
    old = retired_skill(source)
    P.provision(card, root)
    (ws / '.claude/skills/old').symlink_to(old)
    (ws / '.shantytown-tooling.json').write_text(json.dumps({'skills': {
        'search': str(source), 'old': str(old)}}) + '\n')
    fail_ls_files(monkeypatch, 'skills/old')
    with pytest.raises(P.ProvisionError,
                       match='^cannot determine repository-owned kit paths: old$'):
        P.provision(card, root)
    assert (ws / '.claude/skills/old').readlink() == old


@pytest.mark.parametrize('name', ['search', 'old'])
def test_redirect_after_git_check_preserves_tracked_link(job, monkeypatch, name, data_skills):
    root, ws, source, card = job
    P.provision(card, root)
    skills = ws / '.claude/skills'
    if name == 'old':
        # Isolate retirement so an active write cannot catch the swap first.
        data_skills.clear()
        old = ws / 'skills/old'
        old.mkdir(parents=True)
        (skills / name).symlink_to(old)
        (ws / '.shantytown-tooling.json').write_text(json.dumps({
            'skills': {'old': str(old)}}))
    tracked_link = ws / 'owned' / name
    tracked_link.parent.mkdir()
    tracked_link.symlink_to('original')
    git(ws, 'add', 'owned')
    assert git(ws, 'ls-files', 'owned') == f'owned/{name}'
    real_protected = P.protected

    def swap(card, path, **kwargs):
        owned = real_protected(card, path, **kwargs)
        if path == skills / name:
            skills.rename(ws / 'saved')
            skills.symlink_to(tracked_link.parent)
        return owned

    monkeypatch.setattr(P, 'protected', swap)
    with pytest.raises(P.ProvisionError, match=f'parent changed before write: {name}'):
        P.provision(card, root)
    assert tracked_link.readlink() == P.Path('original')


def test_runtime_redirect_before_mkdir_creates_nothing(job, tmp_path, monkeypatch):
    root, ws, source, card = job
    P.provision(card, root)
    outside = tmp_path / 'empty'
    outside.mkdir()
    runtime = ws / '.agents'
    real_protected = P.protected

    def swap(card, path, **kwargs):
        owned = real_protected(card, path, **kwargs)
        if path == runtime / 'skills/search':
            runtime.rename(ws / 'saved')
            runtime.symlink_to(outside)
        return owned

    monkeypatch.setattr(P, 'protected', swap)
    with pytest.raises(P.ProvisionError, match='parent changed before write: search'):
        P.provision(card, root)
    assert list(outside.iterdir()) == []


def test_unreadable_skill_parent_refuses_before_mkdir(job, monkeypatch):
    root, ws, _, card = job
    parent = ws / '.claude/skills'
    real_lstat = P.Path.lstat

    def lstat(self):
        if self == parent:
            raise PermissionError
        return real_lstat(self)

    monkeypatch.setattr(P.Path, 'lstat', lstat)
    with pytest.raises(P.ProvisionError, match='skill link parent unavailable: search'):
        P.provision(card, root)
    assert not parent.exists()


def test_redirect_after_unlink_refuses_replacement(job, tmp_path, monkeypatch):
    root, ws, _, card = job
    P.provision(card, root)
    link = ws / '.claude/skills/search'
    link.unlink()
    link.symlink_to(ws / "untracked")
    outside = tmp_path / 'empty'
    outside.mkdir()
    real_unlink = P.Path.unlink

    def unlink(self, *args, **kwargs):
        real_unlink(self, *args, **kwargs)
        if self == link:
            self.parent.rename(ws / 'saved')
            self.parent.symlink_to(outside)

    monkeypatch.setattr(P.Path, 'unlink', unlink)
    with pytest.raises(P.ProvisionError, match='parent changed before write: search'):
        P.provision(card, root)
    assert list(outside.iterdir()) == []


def test_redirect_during_target_comparison_preserves_tracked_link(job, monkeypatch):
    root, ws, _, card = job
    P.provision(card, root)
    link = ws / '.claude/skills/search'
    link.unlink()
    (ws / 'untracked').mkdir()
    link.symlink_to(ws / 'untracked')
    owned = ws / 'owned/search'
    owned.parent.mkdir()
    owned.symlink_to('original')
    git(ws, 'add', 'owned')
    real_mkdir = P.Path.mkdir
    real_resolve = P.Path.resolve

    def resolve(self, *args, **kwargs):
        target = real_resolve(self, *args, **kwargs)
        if self == link and not link.parent.is_symlink():
            link.parent.rename(ws / 'saved')
            link.parent.symlink_to(owned.parent)
        return target

    def mkdir(self, *args, **kwargs):
        real_mkdir(self, *args, **kwargs)
        if self == link.parent:
            # Wait until the write loop so the earlier ownership probe passes.
            monkeypatch.setattr(P.Path, 'resolve', resolve)

    monkeypatch.setattr(P.Path, 'mkdir', mkdir)
    with pytest.raises(P.ProvisionError, match='parent changed before write: search'):
        P.provision(card, root)
    assert owned.readlink() == P.Path('original')


def test_unreadable_skill_target_preserves_link(job, monkeypatch):
    root, ws, _, card = job
    P.provision(card, root)
    link = ws / '.claude/skills/search'
    link.unlink()
    link.symlink_to(ws / 'untracked')
    before = links(ws)
    real_mkdir = P.Path.mkdir
    real_readlink = os.readlink

    def readlink(path, *args, **kwargs):
        if P.Path(os.fsdecode(path)) == link:
            patch.setattr(os, 'readlink', real_readlink)
            raise OSError(errno.EIO, 'target read failed')
        return real_readlink(path, *args, **kwargs)

    def mkdir(self, *args, **kwargs):
        real_mkdir(self, *args, **kwargs)
        if self == link.parent:
            # Leave the ownership probe and the parent lookup undisturbed.
            patch.setattr(os, 'readlink', readlink)

    with monkeypatch.context() as patch:
        patch.setattr(P.Path, 'mkdir', mkdir)
        with pytest.raises(P.ProvisionError, match='skill link target unavailable: search') as error:
            P.provision(card, root)
    assert error.value.__cause__.errno == errno.EIO
    assert links(ws) == before


def test_missing_skill_target_is_replaced(job):
    root, ws, source, card = job
    P.provision(card, root)
    link = ws / '.claude/skills/search'
    link.unlink()
    link.symlink_to(ws / 'missing')
    P.provision(card, root)
    assert link.readlink() == source
