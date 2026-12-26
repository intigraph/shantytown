import json
import subprocess

import pytest

from shantytown import ephemeral as eph, job_reads, review_delta


@pytest.fixture(params=['github', 'forgejo'])
def review(tmp_path, monkeypatch, request):
    forge = request.param
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    host = 'github.com' if forge == 'github' else 'forge.example'

    def git(*args, code=0):
        result = subprocess.run(['git', *args], cwd=tmp_path, capture_output=True, text=True)
        assert result.returncode == code, result.stderr
        return result.stdout.strip()

    def commit(content):
        (tmp_path / 'file').write_text(content + '\n')
        git('add', 'file')
        git('commit', '-qm', content)
        return git('rev-parse', 'HEAD')

    git('init', '-qb', 'main')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.org')
    git('remote', 'add', 'origin', f'https://{host}/owner/repo.git')
    commit('base')
    git('switch', '-qc', 'other')
    foreign = commit('unrelated')
    git('switch', '-qc', 'topic', 'main')
    old = commit('topic')
    git('switch', 'main')
    main = commit('incoming')
    git('switch', 'topic')
    git('merge', 'main', code=1)
    commit('resolved')
    new = commit('repair')
    repo = dict(full_name='owner/repo')
    rec = dict(name='eph-review-example', job='review', harness='codex', item='it-1',
               state=eph.LIVE, forge=forge, repo=repo['full_name'], pr=7, spawned_at=3,
               head=new, worktree_of=str(tmp_path), administrator='lead', max_turns=40,
               deadline=1_800_000_000, workspace=str(tmp_path))
    info = dict(number=7, head=dict(repo=repo, sha=new), base=dict(repo=repo, sha=main, ref='main'))
    return rec, info, old, new, foreign


def delta(review, old, new):
    rec, info, *_ = review
    return job_reads.read(rec, 'pr-delta', old + '..' + new, root=rec['workspace'],
                          request=lambda path: json.dumps(info))


def test_compare_conflict(review):
    rec, _, old, new, _ = review
    result = delta(review, old, new)
    files, rest = result.split('## Incoming main commits')
    incoming, rest = rest.split('## Merge resolutions')
    resolution, patch = rest.split('## Patch')
    assert 'M\tfile' in files and 'incoming' in incoming and 'repair' not in incoming
    assert 'remerge CONFLICT' in resolution and '+resolved' in resolution
    assert '+repair' in patch and '-topic' in patch
    rules = eph.codex_job_rules(rec, unattended=False)
    assert '"--read"' in rules and 'pattern=["git"], decision="forbidden"' in rules


def test_foreign_heads_and_unverified_reports_refused(review, monkeypatch):
    rec, _, old, new, foreign = review
    prior = dict(rec, spawned_at=1, observed_pr_head=foreign)
    rows = [dict(prior, pr=8), dict(prior, repo='other/repo'),
            dict(prior, forge='github' if rec['forge'] == 'forgejo' else 'forgejo'),
            dict(prior, observed_pr_head=None, reviewed_head=foreign), dict(prior, spawned_at=4)]
    monkeypatch.setattr(eph, 'review_records', lambda *a: rows)
    with pytest.raises(eph.Refused, match='OLD'):
        delta(review, foreign, new)
    with pytest.raises(eph.Refused, match='NEW'):
        delta(review, old, foreign)
    with pytest.raises(eph.Refused, match='full'):
        delta(review, 'main', new)
    rows.extend([prior, dict(prior, spawned_at=2, observed_pr_head=old)])
    assert '-unrelated' in delta(review, foreign, old)
    with pytest.raises(eph.Refused, match='OLD'):
        delta(review, old, foreign)


def test_returning_head_allows_both_chronological_comparisons(review, monkeypatch):
    rec, _, a, _, b = review
    rec['spawned_at'] = 4
    rows = [dict(rec, spawned_at=t, observed_pr_head=head)
            for t, head in enumerate((a, b, a), 1)]
    monkeypatch.setattr(eph, 'review_records', lambda *args: rows)
    assert '+topic' in delta(review, b, a)
    assert '+unrelated' in delta(review, a, b)


@pytest.mark.parametrize('status', [1, 128])
def test_ancestry_exit_status(review, monkeypatch, status):
    original = review_delta.bounded_output

    def ancestry(argv, *args, **kwargs):
        if '--is-ancestor' in argv:
            return status, b'', b''
        return original(argv, *args, **kwargs)

    monkeypatch.setattr(review_delta, 'bounded_output', ancestry)
    with pytest.raises(eph.Refused, match='OLD is not' if status == 1 else 'UNKNOWN'):
        delta(review, review[2], review[3])


def test_missing_old_is_unknown(review):
    with pytest.raises(eph.Refused, match='UNKNOWN'):
        delta(review, 'a' * 40, review[3])


def test_oversized_delta_refused(review, monkeypatch):
    monkeypatch.setattr(review_delta, 'LIMIT', 64)
    with pytest.raises(eph.Refused, match='bound'):
        delta(review, review[2], review[3])


@pytest.mark.parametrize('test_state', ['success', 'failure'])
def test_hold_is_explained_without_hiding_failure(review, test_state):
    rec, info, _, new, _ = review
    info['labels'] = [dict(name='hold')]
    checks = [('hold-gate', 'failure'), ('test', test_state)]

    def request(path):
        if path.endswith('/pulls/7'):
            return json.dumps(info)
        assert f'/commits/{new}/check-runs' in path
        return json.dumps(dict(total_count=2, check_runs=[
            dict(head_sha=new, name=name, conclusion=state) for name, state in checks]))

    def counted(path, **kw):
        return [dict(context=name, status=state, id=i, url='/statuses/' + new)
                for i, (name, state) in enumerate(checks)], 2

    def status():
        return json.loads(job_reads.read(rec, 'pr-status', request=request, counted=counted))

    result = status()
    assert 'prevent merging' in result['hold_gate_note']
    if rec['forge'] == 'forgejo':
        actual = [(row['context'], row['status']) for row in result['statuses']]
    else:
        actual = [(row['name'], row['conclusion']) for row in result['check_runs']]
    assert sorted(actual) == sorted(checks)
    prompt = eph.prompt(rec)
    assert 'repaired pull request, use st agent spawn --read pr-delta' in prompt
    assert 'checks still running are no reason for BLOCKED' in prompt
    info['labels'] = []
    assert 'hold_gate_note' not in status()


def test_wrong_checkout_refused(review):
    rec, _, old, new, _ = review
    subprocess.run(['git', 'remote', 'set-url', 'origin', 'https://github.com/other/repo.git'],
                   cwd=rec['workspace'], check=True)
    with pytest.raises(eph.Refused, match='origin'):
        delta(review, old, new)


def test_cli_preserves_only_verified_pin(review, tmp_path, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    rec, info, old, new, _ = review
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    eph.write(root, rec)
    original = job_reads.read

    def request(path):
        if path.endswith('/pulls/7'):
            return json.dumps(info)
        return json.dumps(dict(total_count=0, check_runs=[]))

    def read(*args, **kw):
        return original(*args, **kw, request=request, counted=lambda *a, **k: ([], 0))

    monkeypatch.setattr(job_reads, 'read', read)
    info['head']['sha'] = old
    assert _st(root, '--read', 'pr-status') == cli.OK
    assert 'observed_pr_head' not in eph.read(root, rec['name'])
    info['head']['sha'] = new
    assert _st(root, '--read', 'pr-status') == cli.OK
    assert eph.read(root, rec['name'])['observed_pr_head'] == new
    info['head']['sha'] = old
    assert _st(root, '--read', 'pr-delta', '--read-id', old + '..' + new) == cli.OK


@pytest.mark.parametrize('over_limit', [False, True])
def test_missing_objects_fetch(review, tmp_path, monkeypatch, over_limit):
    rec, _, old, new, _ = review
    del rec['worktree_of']
    # Route the controller's normal remote to a real local upload-pack.
    host = 'github.com' if rec['forge'] == 'github' else 'forge.example'
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    (home / '.gitconfig').write_text(
        f'[url "{tmp_path.as_uri()}"]\n    insteadOf = https://{host}/owner/repo.git\n')
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    monkeypatch.setattr(review_delta.tempfile, 'tempdir', str(scratch))
    if over_limit:
        monkeypatch.setattr(review_delta, 'FETCH_LIMIT', 256)
        with pytest.raises(eph.Refused, match='fetch failed.*UNKNOWN'):
            delta(review, old, new)
    else:
        assert '+repair' in delta(review, old, new)
    assert not list(scratch.iterdir())


@pytest.mark.parametrize('section', ['Files', 'Incoming main commits', 'Merge resolutions', 'Patch'])
def test_controls_escaped_in_each_section(review, monkeypatch, section):
    original = review_delta.bounded_output

    def with_controls(argv, *args, **kwargs):
        code, data, diagnostic = original(argv, *args, **kwargs)
        if argv[3] in ('diff', 'log'):
            data += b'M\tfile\x1b[2J\r\x7f\xc2\x9b\n'
        return code, data, diagnostic

    monkeypatch.setattr(review_delta, 'bounded_output', with_controls)
    output = delta(review, review[2], review[3])
    part = output.split(f'## {section}\n')[1].split('\n## ')[0]
    assert 'M\tfile' + r'\x1b[2J\x0d\x7f\x9b' + '\n' in part


def test_main_advanced_past_new(review, tmp_path):
    _, info, old, new, _ = review
    subprocess.run(['git', 'switch', 'main'], cwd=tmp_path, check=True)
    subprocess.run(['git', 'merge', '--no-ff', '-m', 'land', new], cwd=tmp_path, check=True)
    info['base']['sha'] = subprocess.check_output(
        ['git', 'rev-parse', 'main'], cwd=tmp_path, text=True).strip()
    with pytest.raises(eph.Refused, match='NEW is already in main.*UNKNOWN'):
        delta(review, old, new)
