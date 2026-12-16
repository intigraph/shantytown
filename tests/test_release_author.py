"""Release bot identity alone is insufficient to cross the outside-author gate."""
import re

import pytest

from shantytown import config, ephemeral as eph
from shantytown.release_author import release_identity, version_only

HEAD = 'a' * 40
REPO = 'org/project'


def pr():
    return {'head': {'sha': HEAD, 'ref': 'release-please--branches--main',
                     'repo': {'full_name': REPO}}, 'base': {'repo': {'full_name': REPO}},
            'user': {'type': 'Bot', 'login': 'github-actions[bot]'},
            'state': 'open', 'draft': False, 'author_association': 'NONE', 'changed_files': 1, 'labels': []}


def document(path, line):
    name = path.rsplit('/', 1)[-1]
    if name == 'pyproject.toml':
        return '[project]\nname = "project"\n' + line
    if name == 'Cargo.toml':
        return '[package]\nname = "project"\n' + line
    if name in {'Cargo.lock', 'uv.lock'}:
        source = 'source = { editable = "." }\n' if name == 'uv.lock' else ''
        return '[[package]]\nname = "project"\n' + source + line
    if name == 'package.json':
        # Helpers also construct npm manifests from TOML-style lock lines.
        line = line.replace('version = ', '"version": ')
        return '{"name": "project",\n' + line.rstrip(',') + '\n}'
    if name == 'package-lock.json':
        version = re.search(r'\d+\.\d+\.\d+', line).group()
        return ('{"name":"project","version":"' + version + '","packages":'
                '{"":{"name":"project","version":"' + version + '"},'
                '"node_modules/dep":{"version":"9.0.0"}}}')
    return line


def files(path='pyproject.toml', old='version = "1.0.0"', new='version = "1.1.0"'):
    return [{'filename': path, 'status': 'modified', 'additions': 1, 'deletions': 1,
             'patch': f'@@ -1 +1 @@\n-{old}\n+{new}',
             'base_content': document(path, old), 'head_content': document(path, new),
             'release_manifest': {side: document(
                 'package.json' if path.endswith('.json') else
                 'pyproject.toml' if path == 'uv.lock' else 'Cargo.toml',
                 line.strip().rstrip(',')) for side, line in [('base', old), ('head', new)]}}]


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


@pytest.mark.parametrize('path,old,new', [
    ('Cargo.toml', '[dependencies.dep]\nversion = "1.0.0"', '[dependencies.dep]\nversion = "2.0.0"'),
    ('pyproject.toml', '[tool.dep]\nversion = "1.0.0"', '[tool.dep]\nversion = "2.0.0"'),
    ('Cargo.lock', '[[package]]\nname = "dep"\nversion = "1.0.0"',
     '[[package]]\nname = "dep"\nversion = "2.0.0"'),
    ('uv.lock', '[[package]]\nname = "dep"\nversion = "1.0.0"',
     '[[package]]\nname = "dep"\nversion = "2.0.0"'),
    ('package.json', '{"dependencies":{"dep":{"version":"1.0.0"}}}',
     '{"dependencies":{"dep":{"version":"2.0.0"}}}'),
    ('package-lock.json', '{"packages":{"node_modules/dep":{"version":"1.0.0"}}}',
     '{"packages":{"node_modules/dep":{"version":"2.0.0"}}}'),
])
def test_dependency_versions_are_not_project_release_metadata(path, old, new):
    fs = files(path, '  "version": "1.0.0",' if path.endswith('.json') else 'version = "1.0.0"',
                     '  "version": "2.0.0",' if path.endswith('.json') else 'version = "2.0.0"')
    fs[0].update(base_content=old, head_content=new)
    assert not version_only(pr(), fs)
    assert 'outside contribution' in gate(pr(), fs)


@pytest.mark.parametrize('tail', ['; run("{v}")', ' + "{v}"', ' if flag else "{v}"'])
def test_python_version_must_be_a_literal_assignment(tail):
    fs = files('__init__.py', '__version__ = "1.0.0"' + tail.format(v='1.0.0'),
               '__version__ = "1.1.0"' + tail.format(v='9.9.9'))
    assert not version_only(pr(), fs)


@pytest.mark.parametrize('path', ['Cargo.lock', 'uv.lock', 'package-lock.json'])
def test_release_and_dependency_bump_together_are_refused(path):
    fs = files(path)
    if path == 'package-lock.json':
        fs = files(path, '  "version": "1.0.0",', '  "version": "1.1.0",')
        fs[0]['head_content'] = fs[0]['head_content'].replace('9.0.0', '9.1.0')
    else:
        fs[0]['base_content'] += '\n[[package]]\nname = "dep"\nversion = "9.0.0"'
        fs[0]['head_content'] += '\n[[package]]\nname = "dep"\nversion = "9.1.0"'
    assert not version_only(pr(), fs)


@pytest.mark.parametrize('field', ['base_content', 'head_content'])
def test_missing_complete_content_is_not_evidence(field):
    fs = files()
    del fs[0][field]
    assert not version_only(pr(), fs)


@pytest.mark.parametrize('path', ['Cargo.toml', 'pyproject.toml', 'package.json',
                                  'Cargo.lock', 'uv.lock', 'package-lock.json'])
def test_own_package_version_is_admitted_with_identity(path):
    old, new = ('  "version": "1.0.0",', '  "version": "1.1.0",') if path.endswith('.json') else (
        'version = "1.0.0"', 'version = "1.1.0"')
    assert version_only(pr(), files(path, old, new))


def test_python_assignment_inside_string_is_not_release_metadata():
    fs = files('__init__.py', '__version__ = "1.0.0"', '__version__ = "1.1.0"')
    for side in ('base', 'head'):
        fs[0][side + '_content'] = 'command = \'\'\'\n' + fs[0][side + '_content'] + '\n\'\'\''
    assert not version_only(pr(), fs)


def test_duplicate_json_keys_do_not_hide_dependency_changes():
    fs = files('package.json', '  "version": "1.0.0",', '  "version": "1.1.0",')
    for side in ('base', 'head'):
        fs[0][side + '_content'] = fs[0][side + '_content'].replace(
            '{', '{"dependencies":{"dep":"1.0.0"},"dependencies":{},', 1)
    assert not version_only(pr(), fs)


def test_contents_reader_pins_lock_and_manifest_to_both_commits():
    import base64
    from shantytown.release_author import release_contents
    p = pr()
    p['base']['sha'] = 'b' * 40
    calls = []

    def gh(path):
        calls.append(path)
        if '/compare/' in path:
            return {'merge_base_commit': {'sha': 'c' * 40}}
        return {'type': 'file', 'encoding': 'base64',
                'content': base64.b64encode(b'full document').decode()}

    result = release_contents(p, files('Cargo.lock'), REPO, gh)
    assert set(calls) == {
        f'repos/{REPO}/contents/{path}?ref={sha}'
        for path in ('Cargo.lock', 'Cargo.toml') for sha in (HEAD, 'c' * 40)} | {
            f'repos/{REPO}/compare/{"b" * 40}...{HEAD}'}
    assert result[0]['release_manifest'] == {'base': 'full document', 'head': 'full document'}
    assert not version_only(p, result)


@pytest.mark.parametrize('response', [{}, {'type': 'file', 'encoding': 'none'},
                                     {'type': 'dir', 'encoding': 'base64'}])
def test_contents_reader_refuses_incomplete_forge_content(response):
    from shantytown.release_author import release_contents
    p = pr()
    p['base']['sha'] = 'b' * 40
    with pytest.raises(ValueError, match='incomplete'):
        release_contents(p, files(), REPO, lambda path:
                         {'merge_base_commit': {'sha': 'b' * 40}} if '/compare/' in path else response)


@pytest.mark.parametrize('path', ['Cargo.toml', 'pyproject.toml', 'package.json'])
def test_manifest_release_cannot_hide_a_dependency_upgrade(path):
    if path.endswith('.json'):
        fs = files(path, '  "version": "1.0.0",', '  "version": "1.1.0",')
        for side, dep in [('base', '9.0.0'), ('head', '9.1.0')]:
            fs[0][side + '_content'] = fs[0][side + '_content'].replace(
                '{', '{"dependencies":{"dep":"' + dep + '"},', 1)
    else:
        fs = files(path)
        for side, dep in [('base', '9.0.0'), ('head', '9.1.0')]:
            fs[0][side + '_content'] += '\n[dependencies.dep]\nversion = "' + dep + '"'
    assert not version_only(pr(), fs)


@pytest.mark.parametrize('path', ['Cargo.lock', 'uv.lock', 'package-lock.json'])
@pytest.mark.parametrize('mutation', ['missing', 'name', 'version'])
def test_lockfile_requires_matching_released_identity(path, mutation):
    fs = files(path, '  "version": "1.0.0",' if path.endswith('.json') else 'version = "1.0.0"',
                     '  "version": "1.1.0",' if path.endswith('.json') else 'version = "1.1.0"')
    if mutation == 'missing':
        del fs[0]['release_manifest']
    elif mutation == 'name':
        fs[0]['release_manifest']['head'] = fs[0]['release_manifest']['head'].replace('project', 'other')
    else:
        fs[0]['release_manifest']['head'] = fs[0]['release_manifest']['head'].replace('1.1.0', '2.0.0')
    assert not version_only(pr(), fs)


@pytest.mark.parametrize('path', ['Cargo.lock', 'uv.lock'])
def test_registry_package_with_same_name_is_not_the_released_package(path):
    fs = files(path)
    for side in ('base', 'head'):
        content = fs[0][side + '_content'].replace('source = { editable = "." }\n', '')
        fs[0][side + '_content'] = content + '\nsource = "registry+https://example.test"'
    assert not version_only(pr(), fs)
