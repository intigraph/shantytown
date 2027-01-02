import json

import pytest

from shantytown import ephemeral as eph, publication_receipt as receipts

HEAD = 'a' * 40


def fixture(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    rec = dict(name='eph-task-abc123', job='task', state=eph.LIVE,
               repo='owner/repo', workspace=str(workspace))
    eph.write(tmp_path, rec)
    receipt = dict(repo='owner/repo', pr=7, branch='wt/eph-task-abc123', head=HEAD, verified=True)
    return rec, receipt, workspace


def test_job_receipt_does_not_take_controller_lock(tmp_path, monkeypatch):
    rec, receipt, workspace = fixture(tmp_path)
    def readonly(*args):
        raise OSError(30, 'Read-only file system')
    monkeypatch.setattr(eph, 'lock', readonly)
    with pytest.raises(OSError, match='Read-only'):
        eph.record_publication(tmp_path, rec['name'], receipt, workspace)
    assert 'pending supervisor merge' in receipts.submit(tmp_path, rec['name'], receipt, workspace)
    assert 'publication' not in eph.read(tmp_path, rec['name'])


@pytest.mark.parametrize('warnings', [False, True])
@pytest.mark.parametrize('forgery', [None, 'job', 'repo', 'pr', 'head', 'branch'])
def test_supervisor_verifies_receipt(tmp_path, monkeypatch, forgery, warnings):
    from shantytown import pr_preflight as preflight
    rec, receipt, workspace = fixture(tmp_path)
    if warnings:
        receipt['authorship'] = 'NOT recorded: create result missing node_id'
        receipt['warnings'] = [{'level': 'WARNING', 'field': 'PR body', 'class': 'digest'}]
    rec['pr'] = 7
    rec['publication_refusal'] = 'earlier refusal'
    rec['publication_binding'] = {'branch': receipt['branch']}
    eph.write(tmp_path, rec)
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    path = workspace / receipts.FILE
    doc = json.loads(path.read_text())
    if forgery == 'job':
        doc['job'] = 'eph-task-def456'
    elif forgery:
        doc['publication'][forgery] = {'repo': 'other/repo', 'pr': 8, 'head': 'b'*40,
                                     'branch': 'other'}[forgery]
    path.write_text(json.dumps(doc))
    monkeypatch.setattr(preflight, 'git', lambda ws, *args:
                        'https://github.com/owner/repo.git' if args[0] == 'remote' else HEAD)
    def api(path):
        return {'number': 7, 'head': {'sha': HEAD, 'ref': receipt['branch'],
                                     'repo': {'full_name': 'owner/repo'}}}
    if forgery:
        with pytest.raises(eph.Refused):
            receipts.merge(tmp_path, rec['name'], api=api)
        assert 'publication' not in eph.read(tmp_path, rec['name'])
        assert eph.read(tmp_path, rec['name'])['publication_refusal'] == 'earlier refusal'
    else:
        assert receipts.merge(tmp_path, rec['name'], api=api) == 'publication recorded'
        assert eph.read(tmp_path, rec['name'])['publication'] == receipt
        assert 'publication_refusal' not in eph.read(tmp_path, rec['name'])


def test_supervisor_finish_merges_before_reporting(tmp_path, monkeypatch):
    from shantytown import pr_preflight as preflight
    rec, receipt, workspace = fixture(tmp_path)
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    monkeypatch.setattr(preflight, 'git', lambda ws, *args:
                        'https://github.com/owner/repo.git' if args[0] == 'remote' else
                        receipt['branch'] if args[0] == 'symbolic-ref' else HEAD)
    monkeypatch.setattr(preflight, 'github', lambda path: {
        'number': 7, 'head': {'sha': HEAD, 'ref': receipt['branch'],
                            'repo': {'full_name': 'owner/repo'}}})
    monkeypatch.setattr(eph, 'run_end', lambda *args: None)
    seen = []
    monkeypatch.setattr(eph, 'notify', lambda record, **kwargs: seen.append(record) or [])
    eph.finish(tmp_path, rec['name'], 'done', 'verified publication', 'report',
               persist_event=None, comment=None, schedule_teardown=lambda name: None, now=1)
    assert seen[0]['publication'] == receipt
    assert 'publication recorded' in seen[0]['result']['summary']


@pytest.mark.parametrize('leased', [False, True])
def test_receipt_uses_tested_branch_or_launch_lease(tmp_path, monkeypatch, leased):
    from shantytown import pr_preflight as preflight
    rec, receipt, workspace = fixture(tmp_path)
    receipt['branch'] = 'repair/published-source'
    if leased:
        rec['publication_binding'] = {'branch': receipt['branch']}
        eph.write(tmp_path, rec)
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    local_branch = 'local-repair' if leased else receipt['branch']
    def git(ws, *args):
        if args[0] == 'remote':
            return 'https://github.com/owner/repo.git'
        return local_branch if args[0] == 'symbolic-ref' else HEAD
    monkeypatch.setattr(preflight, 'git', git)
    monkeypatch.setattr(preflight, 'github', lambda path: {
        'number': 7, 'head': {'sha': HEAD, 'ref': receipt['branch'],
                            'repo': {'full_name': 'owner/repo'}}})
    ended, seen, torn_down = [], [], []
    monkeypatch.setattr(eph, 'run_end', lambda *args: ended.append(args))
    monkeypatch.setattr(eph, 'notify', lambda record, **kwargs: seen.append(record) or [])
    result, problems = eph.finish(tmp_path, rec['name'], 'done', 'published', 'report',
        persist_event=None, comment=None, schedule_teardown=torn_down.append, now=1)
    assert problems == [] and result['publication'] == receipt
    assert result['result']['verdict'] == 'done'
    assert 'publication recorded' in result['result']['summary']
    assert ended and seen and torn_down == [rec['name']]


def test_actual_branch_mismatch_is_not_verified(tmp_path, monkeypatch):
    from shantytown import pr_preflight as preflight
    rec, receipt, workspace = fixture(tmp_path)
    receipt['branch'] = 'other-source'
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    monkeypatch.setattr(preflight, 'git', lambda ws, *args: 'actual-source')
    with pytest.raises(eph.Refused, match='branch differs'):
        receipts.merge(tmp_path, rec['name'], api=lambda path: pytest.fail('unexpected forge read'))
    assert 'publication' not in eph.read(tmp_path, rec['name'])


def test_refused_receipt_still_records_result_and_ends_job(tmp_path, monkeypatch):
    rec, receipt, workspace = fixture(tmp_path)
    def refuse(*args, **kwargs):
        raise eph.Refused('publication receipt branch differs')
    monkeypatch.setattr(receipts, 'merge', refuse)
    ended, seen, torn_down = [], [], []
    monkeypatch.setattr(eph, 'run_end', lambda *args: ended.append(args))
    monkeypatch.setattr(eph, 'notify', lambda record, **kwargs: seen.append(record) or [])
    result, problems = eph.finish(tmp_path, rec['name'], 'blocked', 'proof unverified', 'report',
        persist_event=None, comment=None, schedule_teardown=torn_down.append, now=1)
    assert problems == [] and result['result']['verdict'] == 'blocked'
    assert 'publication receipt retained: publication receipt branch differs' in result['result']['summary']
    assert 'publication' not in result
    assert ended and seen and torn_down == [rec['name']]


@pytest.mark.parametrize('fault', ['sha', 'repo', 'ref', 'number', 'unreadable', 'local-head'])
def test_tested_branch_still_requires_exact_remote_proof(tmp_path, monkeypatch, fault):
    from shantytown import pr_preflight as preflight
    rec, receipt, workspace = fixture(tmp_path)
    receipt['branch'] = 'repair/published-source'
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    def git(ws, *args):
        if args[0] == 'remote':
            return 'https://github.com/owner/repo.git'
        if args[0] == 'symbolic-ref':
            return receipt['branch']
        return 'b' * 40 if fault == 'local-head' else HEAD
    monkeypatch.setattr(preflight, 'git', git)
    head = {'sha': HEAD, 'ref': receipt['branch'], 'repo': {'full_name': 'owner/repo'}}
    if fault == 'sha':
        head['sha'] = 'b' * 40
    elif fault == 'repo':
        head['repo']['full_name'] = 'other/repo'
    elif fault == 'ref':
        head['ref'] = 'other-source'
    info = None if fault == 'unreadable' else {'number': 8 if fault == 'number' else 7, 'head': head}
    with pytest.raises(eph.Refused, match='remote head'):
        receipts.merge(tmp_path, rec['name'], api=lambda path: info)
    assert 'publication' not in eph.read(tmp_path, rec['name'])


# --- the optional title outcome in a receipt ---------------------------------

NOT_BOOLEANS = [None, 0, 1, 'existing PR title kept', '', [], {}]


def _forge(monkeypatch, receipt, tip=HEAD):
    """A forge and checkout that agree the PR's head is `tip`."""
    from shantytown import pr_preflight as preflight
    monkeypatch.setattr(preflight, 'git', lambda ws, *args:
                        'https://github.com/owner/repo.git' if args[0] == 'remote' else
                        receipt['branch'] if args[0] == 'symbolic-ref' else tip)
    return lambda path: {'number': 7, 'head': {'sha': tip, 'ref': receipt['branch'],
                                               'repo': {'full_name': 'owner/repo'}}}


def _write(workspace, name, receipt):
    """A receipt file as another version of the job command could have written it."""
    path = workspace / receipts.FILE
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'job': name, 'publication': receipt}))


@pytest.mark.parametrize('kept', [True, False])
def test_reader_records_a_boolean_title_outcome(tmp_path, monkeypatch, kept):
    rec, receipt, workspace = fixture(tmp_path)
    receipt['title_kept'] = kept
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    api = _forge(monkeypatch, receipt)
    assert receipts.merge(tmp_path, rec['name'], api=api) == 'publication recorded'
    assert eph.read(tmp_path, rec['name'])['publication'] == receipt
    assert receipts.merge(tmp_path, rec['name'], api=api) is None          # idempotent


def test_reader_replaces_a_legacy_row_with_the_reported_outcome(tmp_path, monkeypatch):
    """Absent stays absent: a legacy receipt never becomes true or false."""
    rec, receipt, workspace = fixture(tmp_path)
    api = _forge(monkeypatch, receipt)
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    receipts.merge(tmp_path, rec['name'], api=api)
    assert 'title_kept' not in eph.read(tmp_path, rec['name'])['publication']
    receipts.submit(tmp_path, rec['name'], {**receipt, 'title_kept': False}, workspace)
    receipts.merge(tmp_path, rec['name'], api=api)
    assert eph.read(tmp_path, rec['name'])['publication']['title_kept'] is False


@pytest.mark.parametrize('value', NOT_BOOLEANS)
def test_only_a_real_boolean_is_a_title_outcome(tmp_path, monkeypatch, value):
    """0 == False and 1 == True in Python, so membership in {True, False} is not a check."""
    rec, receipt, workspace = fixture(tmp_path)
    receipt['title_kept'] = value
    with pytest.raises(eph.Refused, match='invalid publication receipt'):
        receipts.submit(tmp_path, rec['name'], receipt, workspace)
    assert not (workspace / receipts.FILE).exists()
    _write(workspace, rec['name'], receipt)
    with pytest.raises(eph.Refused, match='title outcome is not a boolean'):
        receipts.merge(tmp_path, rec['name'], api=_forge(monkeypatch, receipt))
    assert 'publication' not in eph.read(tmp_path, rec['name'])


@pytest.mark.parametrize('kept', [True, False])
def test_a_branch_checkpoint_has_no_title_outcome(tmp_path, monkeypatch, kept):
    rec, receipt, workspace = fixture(tmp_path)
    receipt.update(pr=None, branch_only=True, title_kept=kept)
    with pytest.raises(eph.Refused, match='invalid publication receipt'):
        receipts.submit(tmp_path, rec['name'], receipt, workspace)
    _write(workspace, rec['name'], receipt)
    with pytest.raises(eph.Refused, match='branch checkpoint receipt'):
        receipts.merge(tmp_path, rec['name'], api=_forge(monkeypatch, receipt))
    assert 'branch_checkpoint' not in eph.read(tmp_path, rec['name'])


def test_the_envelope_still_refuses_a_title_outcome(tmp_path, monkeypatch):
    rec, receipt, workspace = fixture(tmp_path)
    (workspace / '.work').mkdir()
    (workspace / receipts.FILE).write_text(json.dumps(
        {'version': 1, 'job': rec['name'], 'publication': receipt, 'title_kept': True}))
    with pytest.raises(eph.Refused, match='receipt job differs'):
        receipts.merge(tmp_path, rec['name'], api=_forge(monkeypatch, receipt))


@pytest.mark.parametrize('kept', [True, False])
def test_a_title_outcome_does_not_follow_a_moved_head(tmp_path, monkeypatch, kept):
    """The title was read back at the tested head; nobody read it at the later one."""
    rec, receipt, workspace = fixture(tmp_path)
    later = 'b' * 40
    receipts.submit(tmp_path, rec['name'], {**receipt, 'title_kept': kept}, workspace)
    monkeypatch.setattr(receipts, 'head_delta', lambda ws, tested, published: dict(
        tested_head=tested, published_head=published, delta_commits=1, delta_files=['docs/a.md'],
        docs_only=True))
    api = _forge(monkeypatch, receipt, tip=later)
    assert 'publication recorded' in receipts.merge(tmp_path, rec['name'], api=api)
    row = eph.read(tmp_path, rec['name'])['publication']
    assert row['head'] == later and row['tested_head'] == HEAD and 'title_kept' not in row
    assert receipts.merge(tmp_path, rec['name'], api=api) is None


def test_the_reader_alone_never_emits_a_title_outcome():
    """--publish answers with a reason string; it must not reach the receipt."""
    result = dict(repo='owner/repo', pr=7, head=HEAD, title_kept='existing PR title kept: ...')
    assert receipts.receipt_of(result) == dict(repo='owner/repo', pr=7, head=HEAD)


def test_failed_hold_comment_receipt_only_signals_a_retry(tmp_path):
    rec, receipt, workspace = fixture(tmp_path)
    rec["hold"] = True
    eph.write(tmp_path, rec)
    payload = receipts.receipt_of({**receipt, "hold": {"pending": {"body": "untrusted"}}})
    assert payload == {**receipt, "hold_missing": True}
    eph.record_publication(tmp_path, rec["name"], payload, workspace)
    retry = eph.read(tmp_path, rec["name"])["hold_retry"]
    assert retry["pr"] == 7 and "body" not in retry


@pytest.mark.parametrize('kept', [None, True, False])
def test_a_missed_hold_and_a_title_outcome_share_one_receipt(tmp_path, monkeypatch, kept):
    """Neither optional field may displace the other on the way to the record."""
    rec, receipt, workspace = fixture(tmp_path)
    result = {**receipt, 'hold': {'pending': {'body': 'untrusted'}}, 'title_kept': 'existing PR title kept'}
    payload = receipts.receipt_of(result, kept)
    outcome = {} if kept is None else {'title_kept': kept}
    assert payload == {**receipt, 'hold_missing': True, **outcome}
    receipts.submit(tmp_path, rec['name'], payload, workspace)
    assert receipts.merge(tmp_path, rec['name'], api=_forge(monkeypatch, receipt)) == 'publication recorded'
    row = eph.read(tmp_path, rec['name'])
    assert row['publication'] == payload and row['hold_retry']['pr'] == 7


@pytest.mark.parametrize('retained', [False, True])
def test_finish_keeps_receipt_details_out_of_checkpoint(tmp_path, monkeypatch, retained):
    from shantytown import task_checkpoint
    rec, _, _ = fixture(tmp_path)
    detail = receipts._delta_note(dict(tested_head=HEAD, published_head='b' * 40,
                                       delta_files=['one.py', 'two files.py'],
                                       docs_only=False, delta_commits=1))

    def merge(*args):
        if retained:
            raise eph.Refused('Verification failed.\nAdditional details.')
        return 'publication recorded' + detail

    summaries = []
    monkeypatch.setattr(receipts, 'merge', merge)
    monkeypatch.setattr(task_checkpoint, 'preserve',
                        lambda *args, **kwargs: summaries.append(kwargs['summary']))
    monkeypatch.setattr(eph, 'run_end', lambda *args: None)
    monkeypatch.setattr(eph, 'notify', lambda *args, **kwargs: [])
    result, _ = eph.finish(tmp_path, rec['name'], 'done', 'Fixed recovery.', 'report',
                           persist_event=None, comment=None, schedule_teardown=lambda name: None, now=1)
    assert ('Additional details.' if retained else detail) in result['result']['summary']
    assert summaries == ['Fixed recovery.']
