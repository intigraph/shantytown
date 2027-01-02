import json
import subprocess

import pytest

from forge_fixtures import FORGEJO, GITHUB
from shantytown import ephemeral as eph, job_reads, review_delta


@pytest.fixture(params=['github', 'forgejo'])
def review(tmp_path, monkeypatch, request):
    forge = request.param
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    host = 'github.com' if forge == GITHUB else 'forge.example'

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
            dict(prior, forge='github' if rec['forge'] == FORGEJO else 'forgejo'),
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
    if rec['forge'] == FORGEJO:
        actual = [(row['context'], row['status']) for row in result['statuses']]
    else:
        actual = [(row['name'], row['conclusion']) for row in result['check_runs']]
    assert sorted(actual) == sorted(checks)
    prompt = eph.prompt(rec)
    assert 'repaired pull request, use st agent spawn --read pr-delta' in prompt
    assert 'intentionally omitted' in prompt and 'numbered part' in prompt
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
    host = 'github.com' if rec['forge'] == GITHUB else 'forge.example'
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


def advance(review, tmp_path):
    rec, info, *_ = review

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True).strip()

    info['base']['sha'] = git('rev-parse', 'main')
    rec['head'] = info['head']['sha'] = git('rev-parse', 'HEAD')
    return rec['head']


def test_large_merge_keeps_repairs_and_merge_edits(review, tmp_path):
    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True)

    git('switch', 'main')
    for n in range(150):
        (tmp_path / f'upstream-{n}').write_text('incoming only\n' * 200)
    git('add', '.')
    git('commit', '-qm', 'oldest incoming')
    for n in range(101):
        git('commit', '--allow-empty', '-qm', f'incoming number {n}')
    git('switch', 'topic')
    git('merge', '--no-commit', 'main')
    (tmp_path / 'upstream-1').write_text('merge edit\n')
    git('commit', '-qam', 'merge')
    (tmp_path / 'added').write_text('small repair\n')
    git('add', '.')
    git('commit', '-qm', 'fix')
    new = advance(review, tmp_path)
    result = delta(review, review[3], new)
    assert len(result) < 16000
    assert '149 files omitted' in result and 'upstream-149' not in result
    assert '102 total' in result and 'oldest incoming' not in result
    assert result.count('incoming number') == 20 and 'incoming number 100' in result
    patch = result.split('## Patch')[1]
    assert '+merge edit' in patch and '+small repair' in patch


def test_reverted_path_named_and_tree_changes_kept(review, tmp_path):
    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True)

    git('switch', 'main')
    for name in ('remove', 'before', 'mode', 'plain'):
        (tmp_path / name).write_text(name + '\n')
    git('add', '.')
    git('commit', '-qm', 'incoming')
    git('switch', 'topic')
    git('merge', '-qm', 'sync', 'main')
    old = advance(review, tmp_path)
    git('restore', '--source=main', 'file')
    git('rm', 'remove')
    git('mv', 'before', 'after')
    (tmp_path / 'mode').chmod(0o755)
    git('commit', '-qam', 'repair')
    result = delta(review, old, advance(review, tmp_path))
    assert 'OLD changed, now matches main: "file"' in result
    patch = result.split('## Patch')[1]
    assert 'a/file' not in patch and 'deleted file mode' in patch
    assert 'rename to after' in patch and 'new mode 100755' in patch


def test_numbered_parts_preserve_evidence_and_head_checks(review, monkeypatch):
    _, _, old, new, foreign = review
    monkeypatch.setattr(review_delta, 'PART_SIZE', 120, raising=False)
    full = delta(review, old, new)
    count = (len(full) + 119) // 120
    pieces = []
    for n in range(1, count + 1):
        header, piece = delta(review, old, new + f':{n}').split('\n', 1)
        assert f'Part {n}/{count}' in header
        pieces.append(piece)
    assert ''.join(pieces) == full
    with pytest.raises(eph.Refused, match='part'):
        delta(review, old, new + f':{count + 1}')
    with pytest.raises(eph.Refused, match='NEW'):
        delta(review, old, foreign + ':1')


def test_criss_cross_keeps_difference_from_either_base(review, tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, text=True).strip()

    _, _, old, _, other = review
    # Both tips merge the same siblings, choosing opposite resolutions.
    main = git('commit-tree', old + '^{tree}', '-p', old, '-p', other, '-m', 'left')
    new = git('commit-tree', other + '^{tree}', '-p', other, '-p', old, '-m', 'right')
    git('branch', '-f', 'main', main)
    git('reset', '--hard', new)
    assert set(git('merge-base', '--all', main, new).splitlines()) == {old, other}
    assert '+unrelated' in delta(review, old, advance(review, tmp_path)).split('## Patch')[1]


def test_linear_repair(review):
    _, _, _, new, _ = review
    old = subprocess.check_output(['git', 'rev-parse', 'HEAD^'],
                                  cwd=review[0]['workspace'], text=True).strip()
    result = delta(review, old, new)
    assert 'M\tfile' in result and '-resolved\n+repair' in result


def test_kept_file_does_not_select_incoming_deletion(review, tmp_path):
    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True)

    git('switch', 'main')
    (tmp_path / 'path').mkdir()
    (tmp_path / 'path' / 'child').write_text('original')
    git('add', 'path')
    git('commit', '-qm', 'directory')
    git('switch', 'topic')
    git('merge', '-qm', 'merge', 'main')
    old = advance(review, tmp_path)
    git('switch', 'main')
    git('rm', 'path/child')
    git('commit', '-qm', 'remove')
    git('switch', 'topic')
    git('merge', '-qm', 'merge', 'main')
    (tmp_path / 'path').write_text('repair')
    git('add', 'path')
    git('commit', '-qm', 'fix')
    result = delta(review, old, advance(review, tmp_path))
    assert 'path/child' not in result and '+repair' in result


@pytest.mark.parametrize('existing', [False, True])
def test_incoming_change_taken_back_after_clean_merge(review, tmp_path, existing):
    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True)

    path = tmp_path / 'x'
    if existing:
        git('switch', 'main')
        path.write_text('original\n')
        git('add', 'x')
        git('commit', '-qm', 'original')
        git('switch', 'topic')
        git('merge', '-qm', 'initial merge', 'main')
    old = advance(review, tmp_path)
    git('switch', 'main')
    path.write_text('incoming\n')
    git('add', 'x')
    git('commit', '-qm', 'incoming')
    git('switch', 'topic')
    git('merge', '-qm', 'clean merge', 'main')
    git('restore', '--source', old, '--staged', '--worktree', 'x')
    git('commit', '-qm', 'take back')
    result = delta(review, old, advance(review, tmp_path))
    files, rest = result.split('## Incoming main commits')
    patch = rest.split('## Patch')[1]
    assert ('M\tx' if existing else 'D\tx') in files
    assert 'incoming change taken back' in files and 'incoming change taken back' in patch
    assert '-incoming' in patch
    assert ('+original' if existing else 'deleted file mode') in patch
    assert 'a/file' not in patch


def test_large_parts_render_once(review, tmp_path, monkeypatch):
    from unittest.mock import Mock

    old = review[3]
    (tmp_path / 'file').write_text('a' * 69715 + '\n')
    subprocess.run(['git', 'commit', '-qam', 'large'], cwd=tmp_path, check=True)
    new = advance(review, tmp_path)
    render = Mock(wraps=review_delta.render)
    monkeypatch.setattr(review_delta, 'render', render)
    full = delta(review, old, new)
    count = (len(full) + review_delta.PART_SIZE - 1) // review_delta.PART_SIZE
    pieces = [delta(review, old, new + f':{i}').split('\n', 1)[1]
              for i in range(1, count + 1)]
    assert ''.join(pieces) == full
    assert count == 5 and len(pieces[0]) == 16000
    assert render.call_count == 1


def test_cached_part_requires_current_proof(review, monkeypatch):
    rec, info, _, new, foreign = review
    rows = [dict(rec, spawned_at=1, observed_pr_head=foreign)]
    monkeypatch.setattr(eph, 'review_records', lambda *args: rows)
    assert '-unrelated' in delta(review, foreign, new + ':1')
    rows.clear()
    with pytest.raises(eph.Refused, match='OLD'):
        delta(review, foreign, new + ':1')
    rows.append(dict(rec, spawned_at=1, observed_pr_head=foreign))
    info['base']['sha'] = new
    with pytest.raises(eph.Refused, match='NEW is already in main'):
        delta(review, foreign, new + ':1')


@pytest.mark.parametrize('damage', ['patch', 'nesting', 'integer'])
def test_damaged_cache_recomputes_part(review, tmp_path, damage):
    _, _, old, new, _ = review
    expected = delta(review, old, new + ':1')
    slot, = (tmp_path / 'review-deltas').iterdir()
    if damage == 'patch':
        record = json.loads(slot.read_text())
        assert '+repair' in record['result']
        record['result'] = record['result'].replace('+repair', '+Repair', 1)
        slot.write_text(json.dumps(record))
    elif damage == 'nesting':
        slot.write_text('[' * 10000 + ']' * 10000)
    else:
        slot.write_text('9' * 10000)
    assert delta(review, old, new + ':1') == expected
    assert '+repair' in json.loads(slot.read_text())['result']
