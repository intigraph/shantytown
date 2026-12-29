import shlex

import pytest

from shantytown import ephemeral, harness
from shantytown.protocols import Agent
from shantytown.resume_brief import Briefs
from shantytown.runtime import ClaudeRuntime


def configure(root, value):
    (root / 'shantytown.toml').write_text(f'[env]\nSHANTY_REMOTE_CONTROL = "{value}"\n')


def launch(root, name='local'):
    card = Agent(name, harness='agy', workspace=str(root), model='test')
    return harness.get('agy').launch(card, str(root / 'settings.json'), root=root)


@pytest.mark.parametrize('resume', [False, True], ids=['new', 'resume'])
def test_crew_opt_in_only_adds_session_flag(tmp_path, resume):
    card = Agent('local', harness='agy', workspace=str(tmp_path), model='test')
    settings = tmp_path / 'settings.json'
    settings.write_text('{}')
    runtime = ClaudeRuntime(None, lambda card: str(settings), root=tmp_path)
    if resume:
        Briefs(tmp_path).put(card.name, 'continue work')
    local = runtime.compose(card)
    assert '--remote' not in local
    configure(tmp_path, 'true')
    remote = runtime.compose(card)
    # The entire difference is one session switch, including the environment.
    assert remote == local + ' --remote-control'
    assert shlex.split(remote).count('--remote-control') == 1
    if resume:
        assert Briefs(tmp_path).peek(card.name)['text'] == 'continue work'


@pytest.mark.parametrize('value', ['false', '0', 'NO', 'off', '1', ' Yes ', 'ON'])
def test_deployment_overrides_environment(tmp_path, monkeypatch, value):
    enabled = value in ('1', ' Yes ', 'ON')
    monkeypatch.setenv('SHANTY_REMOTE_CONTROL', 'false' if enabled else 'true')
    configure(tmp_path, value)
    assert ('--remote-control' in shlex.split(launch(tmp_path))) is enabled


def test_malformed_setting_refuses_crew_launch(tmp_path):
    configure(tmp_path, 'maybe')
    with pytest.raises(harness.Unsupported, match='SHANTY_REMOTE_CONTROL'):
        launch(tmp_path)


@pytest.mark.parametrize('state', [ephemeral.LAUNCHING, ephemeral.LIVE])
@pytest.mark.parametrize('value', ['true', 'maybe'])
def test_bound_job_skips_crew_setting(tmp_path, monkeypatch, state, value):
    configure(tmp_path, value)
    name = 'eph-review-abcdef'
    record = dict(name=name, harness='agy', job='review', state=state)
    monkeypatch.setattr(ephemeral, 'read', lambda root, name: record)
    assert '--remote' not in launch(tmp_path, name)


def test_unreadable_job_identity_refuses_remote_launch(tmp_path, monkeypatch):
    configure(tmp_path, 'true')

    def unreadable(root, name):
        raise OSError('unavailable')

    monkeypatch.setattr(ephemeral, 'read', unreadable)
    with pytest.raises(harness.Unsupported, match='job launch identity unreadable'):
        launch(tmp_path, 'eph-review-abcdef')
