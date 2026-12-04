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
        receipt['warnings'] = [{'level': 'WARNING', 'field': 'PR body', 'class': 'digest'}]
    rec['pr'] = 7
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
    else:
        assert receipts.merge(tmp_path, rec['name'], api=api) == 'publication recorded'
        assert eph.read(tmp_path, rec['name'])['publication'] == receipt


def test_supervisor_finish_merges_before_reporting(tmp_path, monkeypatch):
    from shantytown import pr_preflight as preflight
    rec, receipt, workspace = fixture(tmp_path)
    receipts.submit(tmp_path, rec['name'], receipt, workspace)
    monkeypatch.setattr(preflight, 'git', lambda ws, *args:
                        'https://github.com/owner/repo.git' if args[0] == 'remote' else HEAD)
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
