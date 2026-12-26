"""Neutral deployment settings preserve exact identities and secret boundaries."""
from types import SimpleNamespace

import pytest

from shantytown import account_auth, accounts, agent_types, config, feed_check
from shantytown import forgejo_auth, gate_verdict, stable_vocabulary
from shantytown.deployment_values import forge_value, ontology_base


def test_namespaces_are_configured_per_store(tmp_path, monkeypatch):
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    for base in ('https://graph.example/ontology/', 'https://other.example/ns#'):
        tmp_path.joinpath('shantytown.toml').write_text(
            f'[env]\nSHANTY_ONTO_NS = "{base}"\nSHANTY_DARK_AGENTS = "worker-example"\n')
        assert ontology_base() == base
        assert gate_verdict.pr_iri('PR_example') == base + 'github.PR_example'
        assert f'@prefix q: <{base}>' in agent_types.review_turtle(config.Ephemeral())
        assert stable_vocabulary.aliases('Decision')[0] == base + 'Decision'
        assert feed_check.dark_agents(tmp_path) == {'worker-example'}


def test_neutral_defaults_have_no_private_identity(monkeypatch):
    assert ontology_base() == 'http://shantytown.example/ontology/'
    assert feed_check.dark_agents() == set()


def test_secret_command_passes_reference_as_one_argument(tmp_path):
    tmp_path.joinpath('shantytown.toml').write_text(
        '[env]\nSHANTY_SECRET_COMMAND = "example-secret get --key={reference}"\n')
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout='example-payload\n')
    assert account_auth.resolve_reference('secret:EXAMPLE_KEY', root=tmp_path, run=run) == 'example-payload\n'
    assert calls[0][0] == ['example-secret', 'get', '--key=EXAMPLE_KEY']
    assert calls[0][1]['capture_output'] is True


@pytest.mark.parametrize('command', ['', 'example-secret get'])
def test_secret_command_must_be_configured(command):
    with pytest.raises(accounts.AccountError, match='not configured'):
        account_auth.resolve_reference('secret:EXAMPLE_KEY', environ={'SHANTY_SECRET_COMMAND': command})


def test_secret_command_failure_never_echoes_output():
    def run(*args, **kwargs):
        return SimpleNamespace(returncode=1, stdout='private-example', stderr='private-example')
    with pytest.raises(accounts.AccountError, match='refused') as error:
        account_auth.resolve_reference('secret:EXAMPLE_KEY', environ={
            'SHANTY_SECRET_COMMAND': 'example-secret {reference}'}, run=run)
    assert 'private-example' not in str(error.value)


def test_aliases_warn_and_neutral_names_win(tmp_path, caplog):
    old = 'SHANTY_FORGEJO_TOKEN'
    assert forge_value('TOKEN', {old: 'example-old'}) == 'example-old'
    assert old + ' is deprecated; use SHANTY_FORGE_TOKEN' in caplog.text
    assert forgejo_auth.token({old: 'example-old', 'SHANTY_FORGE_TOKEN': 'example-new'}) == 'example-new'
    policy = config._ephemeral(tmp_path, {
        'forgejo_token_ref': 'env:EXAMPLE_OLD', 'forge_token_ref': 'env:EXAMPLE_NEW'})
    assert policy.forge_token_ref == 'env:EXAMPLE_NEW'
    assert 'use ephemeral.forge_token_ref' in caplog.text
    assert account_auth.resolve_reference('infisical:EXAMPLE_KEY', environ={
        'SHANTY_SECRET_COMMAND': 'example-secret {reference}'}, run=lambda *a, **k:
        SimpleNamespace(returncode=0, stdout='example-payload')) == 'example-payload'
    assert 'use secret:' in caplog.text


def test_metric_prefix_is_neutral_until_a_deployment_declares_one(tmp_path, monkeypatch):
    from shantytown import fleet_storage, gaming, quiet_notice, quiet_time
    from shantytown.deployment_values import metrics_prefix
    assert metrics_prefix(tmp_path) == 'shantytown'
    assert gaming.metrics(gaming.Status()).startswith('# HELP shantytown_gaming_')
    # A deployment keeps the series its alert rules already query by naming the prefix.
    tmp_path.joinpath('shantytown.toml').write_text('[env]\nSHANTY_METRICS_PREFIX = "example"\n')
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    for text in (quiet_time.metrics(quiet_time.read(tmp_path)), quiet_notice.metrics(tmp_path),
                 fleet_storage.metrics(tmp_path)):
        series = [line.split()[0] for line in text.splitlines() if line and not line.startswith('#')]
        assert series and all(name.startswith('example_') for name in series), text


@pytest.mark.parametrize('declared', ['', '9example', 'ex-ample', 'example prefix'])
def test_an_invalid_metric_prefix_falls_back_to_the_neutral_one(tmp_path, declared):
    from shantytown.deployment_values import metrics_prefix
    tmp_path.joinpath('shantytown.toml').write_text(f'[env]\nSHANTY_METRICS_PREFIX = "{declared}"\n')
    assert metrics_prefix(tmp_path) == 'shantytown'


def _series_writers(root):
    from shantytown import fleet_storage, gaming, quiet_notice, quiet_time
    return (gaming.metrics(gaming.Status()), quiet_time.metrics(quiet_time.read(root)),
            quiet_notice.metrics(root), fleet_storage.metrics(root))


def test_an_unset_prefix_is_said_once_per_process(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    _series_writers(tmp_path)
    _series_writers(tmp_path)
    err = capsys.readouterr().err.splitlines()
    assert err == ["st: SHANTY_METRICS_PREFIX is not set; metric series use the fallback prefix "
                   "'shantytown', so alerts and dashboards keyed on another prefix will not see them"]


def test_an_invalid_prefix_is_said_as_invalid(tmp_path, monkeypatch, capsys):
    tmp_path.joinpath('shantytown.toml').write_text('[env]\nSHANTY_METRICS_PREFIX = "le-gacy"\n')
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    _series_writers(tmp_path)
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1 and 'SHANTY_METRICS_PREFIX is not a valid metric name' in err[0]


def test_a_declared_prefix_says_nothing(tmp_path, monkeypatch, capsys):
    tmp_path.joinpath('shantytown.toml').write_text('[env]\nSHANTY_METRICS_PREFIX = "legacy"\n')
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    _series_writers(tmp_path)
    assert capsys.readouterr().err == ''


def test_the_quiet_time_textfile_command_says_it_once(tmp_path, monkeypatch, capsys):
    from shantytown import cli, quiet_time
    monkeypatch.setenv('SHANTY_ROOT', str(tmp_path))
    # Only the textfile write is under test; the sweep never reads this host.
    monkeypatch.setattr(quiet_time, 'probe', lambda root, **k: quiet_time.read(root))
    out = tmp_path / 'textfile' / 'quiet.prom'
    cli.main(['--root', str(tmp_path), 'hold', 'gaming', '--probe', '--metrics', str(out)])
    err = [line for line in capsys.readouterr().err.splitlines() if 'SHANTY_METRICS_PREFIX' in line]
    assert len(err) == 1 and out.read_text().startswith('# HELP shantytown_')
