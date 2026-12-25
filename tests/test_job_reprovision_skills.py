"""A job worktree provisioned once must provision again: st's own links are not a leak.

The skill links st projects into a job worktree point at the canonical skill
source, outside the worktree. The ownership guard resolved them, found the
target outside, and refused the whole host-wide `st ops provision` while any
job was live. These tests pin the repair and every guard it must keep.
"""
import json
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
    assert not output.out
    assert f'registration refused for {JOB}: skill destination leaves workspace: search' in output.err
