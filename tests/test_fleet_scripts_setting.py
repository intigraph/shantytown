"""SHANTY_FLEET_SCRIPTS, then the former folder, for each helper read from it."""
from pathlib import Path
import subprocess

import pytest

from shantytown import classifier_currency, ephemeral as eph
from shantytown import forge_lifecycle, pane_state, pr_preflight

FLEET_SCRIPTS_ENV = 'SHANTY_FLEET_SCRIPTS'

MASKER = 'def mask(text):\n    return "masked by {}"\n'


def install(folder, tag):
    for name in ('scripts/pr-risk.py', 'scripts/mask-secrets.py', 'scripts/lib/stack_repos.py'):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(MASKER.format(tag))
    return folder


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A home whose former folder holds every helper, and one new checkout."""
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('XDG_DATA_HOME', raising=False)
    monkeypatch.delenv('SHANTY_PANE_MASKER', raising=False)
    # Asked of the code, unset: the former folder's name is its own fact.
    old = install(forge_lifecycle._helper().parents[1], 'old')
    return old, install(tmp_path / 'fleet', 'new')


def mapping_helper(monkeypatch):
    """The helper path PR preflight runs for an origin that is not exact."""
    seen = []

    def run(argv, **kwargs):
        if argv[0] == 'git':
            return subprocess.CompletedProcess(argv, 0, 'https://github.com/legacy/name.git\n', '')
        seen.append(Path(argv[1]))
        return subprocess.CompletedProcess(argv, 1, '', '')

    monkeypatch.setattr(pr_preflight.subprocess, 'run', run)
    with pytest.raises(pr_preflight.Refused) as refused:
        pr_preflight.verify_origin(Path('/checkout'), 'owner/name', lambda path: {})
    return seen, str(refused.value)


@pytest.mark.parametrize('declared', [False, True])
def test_each_consumer_reads_the_setting_then_the_former_folder(host, monkeypatch, caplog, declared):
    old, new = host
    if declared:
        monkeypatch.setenv(FLEET_SCRIPTS_ENV, str(new))
    folder, tag = (new, 'new') if declared else (old, 'old')
    assert forge_lifecycle._helper() == folder / 'scripts/pr-risk.py'
    assert pane_state._credential_masker()('x') == f'masked by {tag}'
    assert mapping_helper(monkeypatch)[0] == [folder / 'scripts/lib/stack_repos.py']
    # Three consumers, one folder, one notice; none when the setting is used.
    assert caplog.text.count(f'is deprecated; use {FLEET_SCRIPTS_ENV}') == (0 if declared else 1)


def test_the_deployment_file_declares_it_for_a_plain_module_run(host, tmp_path, monkeypatch):
    root = tmp_path / 'store'
    root.mkdir()
    (root / 'shantytown.toml').write_text(f'[env]\n{FLEET_SCRIPTS_ENV} = "{host[1]}"\n')
    monkeypatch.setenv('SHANTY_ROOT', str(root))
    assert forge_lifecycle._helper() == host[1] / 'scripts/pr-risk.py'


@pytest.mark.parametrize('wrong', ['relative/dir', '~/fleet', '/nonexistent/fleet', ' '])
def test_a_wrong_setting_refuses_by_name_and_never_falls_back(host, monkeypatch, capsys, wrong):
    monkeypatch.setenv(FLEET_SCRIPTS_ENV, wrong)
    with pytest.raises(eph.Refused, match=FLEET_SCRIPTS_ENV):
        forge_lifecycle._helper()
    with pytest.raises(pane_state.JevUnavailable, match=FLEET_SCRIPTS_ENV):
        pane_state.tail('capture')
    ran, refusal = mapping_helper(monkeypatch)
    assert ran == [] and FLEET_SCRIPTS_ENV in refusal and 'remote set-url origin' in refusal
    assert classifier_currency.main() == 2
    assert FLEET_SCRIPTS_ENV in capsys.readouterr().out


def test_a_folder_without_the_helper_is_wrong_too(host, monkeypatch):
    (host[1] / 'scripts/pr-risk.py').unlink()
    monkeypatch.setenv(FLEET_SCRIPTS_ENV, str(host[1]))
    with pytest.raises(eph.Refused, match='scripts/pr-risk.py'):
        forge_lifecycle._helper()


@pytest.mark.parametrize('value', [None, ''])
def test_with_neither_each_consumer_behaves_as_before(tmp_path, monkeypatch, caplog, value):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('XDG_DATA_HOME', raising=False)
    monkeypatch.delenv('SHANTY_PANE_MASKER', raising=False)
    if value is not None:
        monkeypatch.setenv(FLEET_SCRIPTS_ENV, value)
    former = forge_lifecycle._helper()
    assert former.is_relative_to(tmp_path / '.local/share') and not former.exists()
    with pytest.raises(pane_state.JevUnavailable):
        pane_state.tail('capture')
    assert 'remote set-url origin' in mapping_helper(monkeypatch)[1]
    assert FLEET_SCRIPTS_ENV not in caplog.text  # nothing old was used


def test_the_masker_setting_still_comes_first(host, tmp_path, monkeypatch):
    own = tmp_path / 'own.py'
    own.write_text(MASKER.format('own'))
    monkeypatch.setenv('SHANTY_PANE_MASKER', str(own))
    monkeypatch.setenv(FLEET_SCRIPTS_ENV, 'relative/dir')
    assert pane_state._credential_masker()('x') == 'masked by own'


def test_the_former_folder_follows_each_caller_s_data_home(host, tmp_path, monkeypatch):
    data = install(tmp_path / 'xdg' / host[0].name, 'xdg')
    monkeypatch.setenv('XDG_DATA_HOME', str(data.parent))
    assert pane_state._credential_masker()('x') == 'masked by xdg'
    assert mapping_helper(monkeypatch)[0] == [data / 'scripts/lib/stack_repos.py']
    assert forge_lifecycle._helper() == host[0] / 'scripts/pr-risk.py'
