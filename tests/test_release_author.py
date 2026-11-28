"""Release bot identity alone is insufficient to cross the outside-author gate."""
import pytest

from shantytown import config, ephemeral as eph
from shantytown.release_author import release_identity, version_only

HEAD = 'a' * 40
REPO = 'org/project'


def pr():
    return {'head': {'sha': HEAD, 'ref': 'release-please--branches--main',
                     'repo': {'full_name': REPO}}, 'base': {'repo': {'full_name': REPO}},
            'user': {'type': 'Bot', 'login': 'github-actions[bot]'},
            'state': 'open', 'draft': False, 'author_association': 'NONE', 'changed_files': 1}


def files(path='pyproject.toml', old='version = "1.0.0"', new='version = "1.1.0"'):
    return [{'filename': path, 'status': 'modified', 'additions': 1, 'deletions': 1,
             'patch': f'@@ -1 +1 @@\n-{old}\n+{new}'}]


def gate(p, fs, **kw):
    return eph.merge_gate({'name': 'merge', 'job': 'merge', 'state': eph.LIVE, 'repo': REPO},
                          HEAD, p, [], [{'name': 'ci', 'status': 'completed',
                                         'conclusion': 'success'}], review_mode='none',
                          release_files=fs, **kw)


@pytest.mark.parametrize('branch', ['release-please--branches--main', 'release-plz-2026-11-28T00-00-00Z'])
def test_release_author_crosses_only_the_outside_author_gate(branch):
    p = pr()
    p['head']['ref'] = branch
    assert gate(p, files()) == ''
    assert 'outside contribution' in gate(p, files(), release_bots=())
    assert 'draft' in gate(dict(p, draft=True), files())
    assert 'head moved' in gate(dict(p, head=dict(p['head'], sha='b'*40)), files())


@pytest.mark.parametrize('mutation', ['user', 'bot', 'branch', 'fork', 'base', 'missing'])
def test_outside_authors_and_unproven_identity_stay_refused(mutation):
    p = pr()
    if mutation == 'user': p['user']['type'] = 'User'
    if mutation == 'bot': p['user']['login'] = 'stranger[bot]'
    if mutation == 'branch': p['head']['ref'] = 'feature/release-please'
    if mutation == 'fork': p['head']['repo']['full_name'] = 'outside/project'
    if mutation == 'base': p['base']['repo']['full_name'] = 'outside/project'
    if mutation == 'missing': del p['head']['repo']
    assert not release_identity(p, REPO)
    assert 'outside contribution' in gate(p, files())


@pytest.mark.parametrize('bad', [None, [], files('src/main.py'),
    files(new='version = "1.1.0"; exec("bad")'), files('pyproject.toml', 'name = "1.0.0"', 'name = "1.1.0"'),
    files('__init__.py', 'execute("1.0.0")', 'execute("1.1.0")'),
    [dict(files()[0], additions=2)], [dict(files()[0], status='renamed')],
    [dict(files()[0], patch=None)]])
def test_source_changes_and_incomplete_patches_do_not_grant_authority(bad):
    assert not version_only(pr(), bad)
    assert 'outside contribution' in gate(pr(), bad)


def test_complete_inventory_and_changelog_are_required():
    p = pr()
    assert not version_only(dict(p, changed_files=2), files())
    log = {'filename': 'CHANGELOG.md', 'status': 'modified', 'additions': 2,
           'deletions': 0, 'patch': '@@ -1 +1,3 @@\n+## [1.1.0]\n+release notes\n context'}
    assert version_only(dict(p, changed_files=2), files() + [log])
    assert not version_only(p, [log])  # No version metadata.
    assert not version_only(dict(p, changed_files=100), files()*100)


@pytest.mark.parametrize('path,old,new', [
    ('.release-please-manifest.json', '{".":"0.4.0"}', '{".":"0.5.0"}'),
    ('package/__init__.py', '__version__ = "0.9.1"  # x-release-please-version',
     '__version__ = "0.10.0"  # x-release-please-version'),
    ('package.json', '  "version": "0.4.0",', '  "version": "0.5.0",'),
    ('package-lock.json', '      "version": "0.4.0",', '      "version": "0.5.0",'),
    ('version.txt', '0.9.1', '0.10.0'), ('Cargo.lock', 'version = "0.9.1"', 'version = "0.10.0"')])
def test_python_and_rust_release_metadata(path, old, new):
    assert version_only(pr(), files(path, old, new))


def test_release_bot_config_is_validated_and_can_disable_exception(tmp_path):
    assert 'github-actions[bot]' in config.load(tmp_path).ephemeral.release_bots
    path = tmp_path / config.CONFIG_NAME
    path.write_text('[ephemeral]\nrelease_bots = []\n')
    assert config.load(tmp_path).ephemeral.release_bots == ()
    path.write_text('[ephemeral]\nrelease_bots = ["ordinary-user"]\n')
    with pytest.raises(config.ConfigError, match='release_bots'):
        config.load(tmp_path)


def test_release_author_does_not_waive_reviews_or_red_checks():
    rec = {'name': 'merge', 'job': 'merge', 'state': eph.LIVE, 'repo': REPO}
    green = [{'name': 'ci', 'status': 'completed', 'conclusion': 'success'}]
    assert 'non-author APPROVE' in eph.merge_gate(rec, HEAD, pr(), [], green, release_files=files())
    assert 'not green' in eph.merge_gate(rec, HEAD, pr(), [],
        [dict(green[0], conclusion='failure')], review_mode='none', release_files=files())
    assert 'requests changes' in eph.merge_gate(rec, HEAD, pr(),
        [{'user': {'login': 'reviewer'}, 'state': 'CHANGES_REQUESTED'}], green,
        review_mode='none', release_files=files())
