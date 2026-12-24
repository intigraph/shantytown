"""SHANTY_FLEET_SCRIPTS: set, unset and malformed, for each consumer."""
import pytest

from shantytown import ephemeral as eph
from shantytown import forge_lifecycle, pane_state
from shantytown.deployment_values import fleet_scripts_dir


def test_fleet_scripts_dir_set_unset_malformed(tmp_path):
    assert fleet_scripts_dir({}) is None
    assert fleet_scripts_dir({'SHANTY_FLEET_SCRIPTS': '  '}) is None
    assert fleet_scripts_dir({'SHANTY_FLEET_SCRIPTS': str(tmp_path)}) == tmp_path
    with pytest.raises(ValueError, match='absolute'):
        fleet_scripts_dir({'SHANTY_FLEET_SCRIPTS': 'relative/dir'})


def test_landing_helper_comes_from_the_setting(tmp_path, monkeypatch):
    monkeypatch.setenv('SHANTY_FLEET_SCRIPTS', str(tmp_path))
    assert forge_lifecycle._helper() == tmp_path / 'scripts/pr-risk.py'


@pytest.mark.parametrize('value', [None, 'relative/dir'])
def test_landing_refuses_without_a_usable_setting(monkeypatch, value):
    if value is None:
        monkeypatch.delenv('SHANTY_FLEET_SCRIPTS', raising=False)
    else:
        monkeypatch.setenv('SHANTY_FLEET_SCRIPTS', value)
    with pytest.raises(eph.Refused, match='forge landing refused'):
        forge_lifecycle._helper()


def test_pane_masker_comes_from_the_setting(tmp_path, monkeypatch):
    monkeypatch.delenv('SHANTY_PANE_MASKER', raising=False)
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/mask-secrets.py').write_text('def mask(text):\n    return "masked"\n')
    monkeypatch.setenv('SHANTY_FLEET_SCRIPTS', str(tmp_path))
    assert pane_state._credential_masker()('x') == 'masked'


@pytest.mark.parametrize('value', [None, 'relative/dir'])
def test_pane_masker_refuses_without_a_usable_setting(monkeypatch, value):
    monkeypatch.delenv('SHANTY_PANE_MASKER', raising=False)
    if value is None:
        monkeypatch.delenv('SHANTY_FLEET_SCRIPTS', raising=False)
    else:
        monkeypatch.setenv('SHANTY_FLEET_SCRIPTS', value)
    with pytest.raises(pane_state.JevUnavailable, match='SHANTY_FLEET_SCRIPTS'):
        pane_state._credential_masker()
