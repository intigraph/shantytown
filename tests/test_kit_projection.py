import json
import sys

import pytest

from shantytown import provision, tooling
from shantytown.job_validation import validate
from shantytown.kit_projection import RECEIPT, record
from shantytown.pr_preflight import Refused
from shantytown.protocols import Agent
from test_pr_preflight_scratch import World


@pytest.fixture
def projected(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    world = World(repo)
    store = tmp_path / 'store'
    directory = store / 'provision'
    directory.mkdir(parents=True)
    (directory / provision.MCP_TEMPLATE).write_text('{"mcpServers": {}}')
    (directory / provision.CONSENT_TEMPLATE).write_text('{}')
    manifest = tooling.Manifest('test-tooling', {}, {}, 'projected instructions')
    monkeypatch.setattr(tooling, 'load', lambda *a, **kw: manifest)
    card = Agent(name='ellie', workspace=str(repo))
    provision.provision(card, store)
    return world, card, store


@pytest.mark.usefixtures("dead_forge_transport")
def test_untracked_projection_passes_preflight_and_validation(projected):
    world, card, store = projected
    assert world.git('ls-files').decode().splitlines() == ['source.py']
    assert 'AGENTS.md' in json.loads((world.root / RECEIPT).read_text())['files']
    assert world.create()['candidate']['files'] == ['source.py']
    check = 'from pathlib import Path; assert not Path("AGENTS.md").exists(); assert not Path(".claude").exists()'
    assert validate(world.root, [sys.executable, '-c', check]) == 0
    provision.provision(card, store)
    assert world.create()['candidate']['files'] == ['source.py']


@pytest.mark.parametrize('name', ['unrelated', '.claude/unrelated', 'AGENTS.md'])
def test_extra_or_changed_projection_refuses(projected, name):
    world, _, _ = projected
    (world.root / name).write_text('uncommitted candidate')
    with pytest.raises(Refused, match='commit candidate'):
        world.create()
    with pytest.raises(Refused, match='commit candidate'):
        validate(world.root, [sys.executable, '-c', 'pass'])
    assert not world.writes


@pytest.mark.usefixtures("dead_forge_transport")
def test_projection_records_arbitrary_emitted_path_and_symlink(tmp_path):
    world = World(tmp_path)
    @record
    def emit(card):
        (tmp_path / 'new-runtime').write_text('kit')
        (tmp_path / 'runtime-alias').symlink_to('new-runtime')
    emit(Agent(name='test', workspace=str(tmp_path)))
    assert world.create()['candidate']['files'] == ['source.py']
    (tmp_path / 'runtime-alias').unlink()
    (tmp_path / 'runtime-alias').symlink_to('source.py')
    with pytest.raises(Refused, match='projected kit changed'):
        world.create()


@pytest.mark.parametrize('kind', ['malformed', 'symlink', 'parent-symlink'])
def test_invalid_receipt_fails_closed(projected, tmp_path, kind):
    world, _, _ = projected
    receipt = world.root / RECEIPT
    if kind == 'malformed':
        receipt.write_text('not json')
    elif kind == 'symlink':
        receipt.unlink()
        receipt.symlink_to(tmp_path / 'missing')
    else:
        receipt.unlink()
        receipt.parent.rmdir()
        receipt.parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(Refused, match='commit candidate'):
        world.create()


@pytest.mark.usefixtures("dead_forge_transport")
def test_hook_ledger_remains_runtime_scratch(projected):
    world, _, _ = projected
    ledger = world.root / '.bobbin/metrics.jsonl'
    ledger.parent.mkdir()
    ledger.write_text('runtime state')
    assert world.create()['candidate']['files'] == ['source.py']
