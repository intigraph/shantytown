"""A repository's harness files remain source, even in an ephemeral workspace."""
import hashlib
import json
import subprocess
import sys

import pytest

from shantytown import ephemeral as eph, provision as P
from shantytown.protocols import Agent
from shantytown.job_validation import validate
from test_provision import root, ws  # noqa: F401
from test_tooling_manifest import kit  # noqa: F401


def git(ws, *args):
    return subprocess.run(['git', '-C', str(ws), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def test_job_preserves_tracked_instructions_and_mcp(root, ws):
    git(ws, 'init', '-q')
    git(ws, 'config', 'user.name', 'Test')
    git(ws, 'config', 'user.email', 'test@example.com')
    (ws / 'CLAUDE.md').write_text('Repository instructions\n')
    (ws / 'AGENTS.md').symlink_to('CLAUDE.md')
    (ws / '.mcp.json').write_text('{"mcpServers": {"repository": {"command": "repo-tool"}}}\n')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'repository harness files')
    before = {p: (ws / p).read_bytes() for p in ('.mcp.json', 'AGENTS.md', 'CLAUDE.md')}
    base = git(ws, 'rev-parse', 'HEAD')
    name = 'eph-task-abcdef'
    eph.write(root, {'name': name, 'harness': 'claude', 'job': 'task',
                     'state': eph.LAUNCHING, 'workspace': str(ws), 'worktree_base_sha': base})
    card = Agent(name=name, workspace=str(ws), harness='claude')
    P.provision(card, root)
    P.provision(card, root)
    assert before == {p: (ws / p).read_bytes() for p in before}
    assert git(ws, 'diff', '--name-only') == ''
    assert P.missing_kit(card, root) == []
    from shantytown.workspace_kit import mcp_path
    kit = mcp_path(ws, name)
    assert kit != ws / '.mcp.json'
    assert set(json.loads(kit.read_text())['mcpServers']) == {'bobbin', 'homelab'}
    rec = eph.read(root, name)
    assert eph.trust_surface_refusal(rec, expected_servers=['bobbin', 'homelab']) == ''
    assert not eph.worktree_holds_work(ws, base)
    note = ws / '.work/candidate.txt'
    note.write_text('unfinished source work')
    assert git(ws, 'status', '--porcelain', '--', '.work/') == ''
    assert eph.worktree_holds_work(ws, base)
    note.unlink()
    assert not eph.worktree_holds_work(ws, base)
    assert validate(ws, [sys.executable, '-c',
                         'import json; assert "repository" in json.load(open(".mcp.json"))["mcpServers"]']) == 0
    (ws / '.mcp.json').write_text('{}')
    assert eph.trust_surface_refusal(rec, expected_servers=['bobbin', 'homelab'])
    (ws / '.mcp.json').write_bytes(before['.mcp.json'])
    kit.write_text('{}')
    assert eph.trust_surface_refusal(rec, expected_servers=['bobbin', 'homelab'])


def test_manifest_preserves_tracked_instruction_bytes(kit):
    root, ws, config, data, _ = kit
    git(ws, 'init', '-q')
    git(ws, 'config', 'user.name', 'Test')
    git(ws, 'config', 'user.email', 'test@example.com')
    git(ws, 'add', 'AGENTS.md', 'CLAUDE.md')
    git(ws, 'commit', '-qm', 'instructions')
    before = {name: (ws / name).read_bytes() for name in ('AGENTS.md', 'CLAUDE.md')}
    card = Agent(name='eph-task-abcdef', harness='claude', workspace=str(ws))
    P.provision(card, root)
    assert {name: (ws / name).read_bytes() for name in before} == before
    assert P.missing_kit(card, root) == []
    assert not git(ws, 'diff', '--name-only')


def test_repository_runtime_hooks_refuse_before_overwrite(root, ws):
    import pytest
    git(ws, 'init', '-q')
    git(ws, 'config', 'user.name', 'Test')
    git(ws, 'config', 'user.email', 'test@example.com')
    path = ws / '.agents/hooks.json'
    path.parent.mkdir()
    path.write_text('{"repository": true}')
    git(ws, 'add', '.')
    git(ws, 'commit', '-qm', 'repository hooks')
    with pytest.raises(P.ProvisionError, match='repository-owned'):
        P.provision(Agent(name='eph-task-abcdef', workspace=str(ws)), root)
    assert path.read_text() == '{"repository": true}'
    assert not git(ws, 'diff', '--name-only')


@pytest.mark.usefixtures("dead_forge_transport")
def test_publish_contains_only_candidate_source(root, ws):
    from test_pr_preflight_scratch import World
    world = World(ws)
    (ws / '.mcp.json').write_text('{"mcpServers": {}}')
    (ws / 'AGENTS.md').write_text('Repo rules\n')
    git(ws, 'add', '.mcp.json', 'AGENTS.md')
    git(ws, 'commit', '-qm', 'tracked harness files')
    world.base = git(ws, 'rev-parse', 'HEAD')
    (ws / 'source.py').write_text('fixed\n')
    git(ws, 'commit', '-qam', 'candidate fix')
    world.head = git(ws, 'rev-parse', 'HEAD')
    card = Agent(name='eph-task-abcdef', workspace=str(ws), harness='claude')
    P.provision(card, root)
    from shantytown.harness import ClaudeHarness
    launch = ClaudeHarness().launch(card, str(root / 'provision' / P.CONSENT_TEMPLATE), root=root)
    assert '--strict-mcp-config --mcp-config ' + str(ws / '.shantytown-mcp.json') in launch
    result = world.create()
    assert result['candidate']['files'] == ['source.py']
    assert len(world.writes) == 1
    assert not git(ws, 'diff', '--name-only')


def test_shadow_path_cannot_be_tracked_or_redirected(root, ws):
    import pytest
    from shantytown.workspace_kit import mcp_path
    git(ws, 'init', '-q')
    (ws / '.mcp.json').write_text('{}')
    git(ws, 'add', '.mcp.json')
    shadow = ws / '.shantytown-mcp.json'
    shadow.symlink_to(ws / 'other')
    with pytest.raises(ValueError, match='symlink'):
        mcp_path(ws, 'eph-task-abcdef')
    shadow.unlink()
    shadow.write_text('{}')
    git(ws, 'add', '.shantytown-mcp.json')
    with pytest.raises(ValueError, match='repository-owned'):
        mcp_path(ws, 'eph-task-abcdef')


def test_shadow_is_optional_only_during_preflight(root, ws):
    git(ws, 'init', '-q')
    git(ws, 'config', 'user.name', 'Test')
    git(ws, 'config', 'user.email', 'test@example.com')
    (ws / '.mcp.json').write_text('{}')
    git(ws, 'add', '.mcp.json')
    git(ws, 'commit', '-qm', 'repository MCP')
    rec = dict(name='eph-task-abcdef', workspace=str(ws),
               worktree_base_sha=git(ws, 'rev-parse', 'HEAD'))
    assert eph.trust_surface_refusal(rec, before_provision=True) == ''
    assert eph.trust_surface_refusal(rec) == f'FileNotFoundError (errno 2): {ws / ".shantytown-mcp.json"}'
    # A pre-existing foreign shadow is never excused by preflight.
    (ws / '.shantytown-mcp.json').write_text('{}')
    assert eph.trust_surface_refusal(rec, before_provision=True)
    (ws / '.mcp.json').write_text('{"changed": true}')
    (ws / '.shantytown-mcp.json').unlink()
    assert 'tracked trust surface differs' in eph.trust_surface_refusal(rec, before_provision=True)


def test_mcp_refusal_distinguishes_content_errors(root, ws):
    git(ws, 'init', '-q')
    git(ws, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '--allow-empty', '-qm', 'base')
    rec = dict(name='eph-task-abcdef', workspace=str(ws),
               worktree_base_sha=git(ws, 'rev-parse', 'HEAD'))
    path = ws / '.mcp.json'
    for body, reason in [
        (b'{', 'invalid JSON (JSONDecodeError)'),
        (b'\xff', 'invalid JSON (UnicodeDecodeError)'),
        (b'[]', 'MCP document must be a JSON object'),
        (b'{"mcpServers": []}', 'mcpServers must be a JSON object'),
        (b'{"mcpServers": null}', 'mcpServers must be a JSON object'),
    ]:
        path.write_bytes(body)
        assert eph.trust_surface_refusal(rec) == f'{reason}: {path} (sha256 {hashlib.sha256(body).hexdigest()})'
