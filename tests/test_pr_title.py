"""A parseable PR title and visible sections are separate release-note gates."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/check-pr-title.py'
spec = importlib.util.spec_from_file_location('pr_title', SCRIPT)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


@pytest.mark.parametrize('kind', policy.TYPES)
def test_supported_types_are_valid_and_visible(kind):
    assert policy.valid(f'{kind}: a change')
    assert policy.valid(f'{kind}(inbox)!: a breaking change')
    sections = json.loads((ROOT / 'release-please-config.json').read_text())['packages']['.']['changelog-sections']
    assert any(row['type'] == kind and row['hidden'] is False for row in sections)


@pytest.mark.parametrize('title', [
    'Enforce ten-item local assignment cap', 'Fix: uppercase', 'unknown: a change',
    'fix:', 'fix: ', 'fix:  summary', 'fix(): summary', 'fix( ): summary',
    'fix(inbox\n): summary', 'fix: summary\nsecond line', None, 123,
])
def test_refuses_unparseable_titles(title):
    assert not policy.valid(title)


@pytest.mark.parametrize('title', [
    'fix: a change (aegis-abc123)', 'feat!: a change [hq-abc123.2.10]',
    'docs: qp-abcdefghij', 'fix(scope): gassy-abc123',
])
def test_tracker_titles_are_refused_without_rewrite(title):
    assert not policy.valid(title)


SETTING = 'SHANTY_TRACKER_ID_PREFIXES'


def run_title(tmp_path, title, value):
    event = tmp_path / 'event.json'
    event.write_text(json.dumps({'pull_request': {'title': title}}))
    env = {k: v for k, v in os.environ.items() if k != SETTING}
    env.update(GITHUB_EVENT_NAME='pull_request', GITHUB_EVENT_PATH=str(event))
    if value is not None:
        env[SETTING] = value
    return subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)


@pytest.mark.parametrize('value', ['task,ops', 'task ops', ' ops,\n task ', 'my-team task'])
def test_configured_prefixes_replace_the_built_in_list(tmp_path, value):
    refused = run_title(tmp_path, 'fix: a change [task-abc123]', value)
    assert refused.returncode == 1 and 'without tracker IDs' in refused.stderr
    former = 'hq' + '-abc123'  # joined at run time: no literal tracker ID here
    accepted = run_title(tmp_path, f'fix: a change [{former}]', value)
    assert accepted.returncode == 0
    assert 'built-in' not in refused.stdout + accepted.stdout


@pytest.mark.parametrize('value,problem', [
    (None, 'is not set'), ('', 'is not set'), (' , ', 'is not set'),
    ('task,Bad!', 'is not a list'), ('.*', 'is not a list'), ('task|', 'is not a list'),
])
def test_without_a_usable_list_the_built_in_one_stays_and_says_so(tmp_path, value, problem):
    for prefix in ('aegis', 'hq', 'gassy', 'qp'):
        refused = run_title(tmp_path, f'fix: a change [{prefix}-abc123]', value)
        assert refused.returncode == 1
        assert f'{SETTING} {problem}' in refused.stdout
        assert 'built-in tracker prefix list is in force' in refused.stdout
    assert run_title(tmp_path, 'fix: a change', value).returncode == 0


def test_public_refs_and_near_matches_are_preserved():
    assert policy.valid('fix: keep #42 and model-v2 and not-aegis-abc123')
    assert policy.valid('fix: keep aegis-abc123.2suffix and aegis-abc123.label')


@pytest.mark.parametrize('payload,accepted', [
    ({'pull_request': {'title': 'fix: a change'}}, True),
    ({'pull_request': {'title': 'Unparseable title'}}, False),
    ({'pull_request': {'title': 'fix: a change [aegis-abc123]'}}, False),
    ({'pull_request': {}}, False), ({}, False), ([], False),
])
def test_actual_event_cli(tmp_path, monkeypatch, payload, accepted):
    event = tmp_path / 'event.json'
    event.write_text(json.dumps(payload))
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    run = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
    assert (run.returncode == 0) is accepted
    assert 'Traceback' not in run.stderr


def test_push_does_not_require_pr_payload(monkeypatch):
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    monkeypatch.delenv('GITHUB_EVENT_PATH', raising=False)
    assert subprocess.run([sys.executable, str(SCRIPT)], capture_output=True).returncode == 0


@pytest.mark.parametrize('head,accepted', [('a', True), ('b', False), ('', False)])
def test_merge_group_requires_matching_head(monkeypatch, head, accepted):
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'merge_group')
    monkeypatch.setenv('GITHUB_SHA', 'a')
    monkeypatch.setenv('GROUP_HEAD', head)
    assert (policy.main() == 0) is accepted


def test_edits_and_ready_for_review_only_trigger_the_standalone_title_check():
    workflows = ROOT / '.github/workflows'
    suite = yaml.safe_load((workflows / 'ci.yml').read_text())
    actions = {'opened', 'synchronize', 'reopened'}
    assert suite[True]['merge_group'] == {'types': ['checks_requested']}
    assert suite[True]['push'] == {'branches': ['main']}
    assert suite[True]['pull_request']['branches'] == ['main']
    assert set(suite[True]['pull_request']['types']) == actions
    assert 'check-pr-title.py' not in str(suite['jobs'])

    title = yaml.safe_load((workflows / 'pr-title.yml').read_text())
    assert title[True]['pull_request']['branches'] == ['main']
    assert set(title[True]['pull_request']['types']) == actions | {'edited', 'ready_for_review'}
    assert title[True]['merge_group'] == {'types': ['checks_requested']}
    job = title['jobs']['pr-title']
    assert job['name'] == 'pr-title'
    assert 'if' not in job and 'needs' not in job
    assert not job.get('continue-on-error')
    step, = [s for s in job['steps'] if s.get('name') == 'Conventional squash title']
    assert 'if' not in step and not step.get('continue-on-error')
    assert step['run'] == 'python scripts/check-pr-title.py'
    assert step['env']['GROUP_HEAD'] == '${{ github.event.merge_group.head_sha }}'
    assert step['env'][SETTING] == '${{ vars.SHANTY_TRACKER_ID_PREFIXES }}'
