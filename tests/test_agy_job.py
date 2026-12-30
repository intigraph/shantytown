import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from shantytown import agy_job


def stream(model='gemini-test', **result):
    data={'status':'SUCCESS','response':json.dumps({'verdict':'APPROVE','summary':'No defects in supplied diff','findings':[]})}
    data.update(result)
    return '\n'.join(json.dumps(x) for x in [{'event':'init','init':{'model':model}},{'event':'result','result':data}])


def test_verdict_requires_exact_model_complete_response_and_schema():
    assert agy_job.parse_result(stream(),'gemini-test')[0]['verdict']=='APPROVE'
    for value in [stream(model='fallback'),stream(response=' '),stream(finished_reason='print_timeout'),
                  stream(response='{"verdict":"APPROVE","summary":"x"}'),
                  stream(response='{"verdict":"APPROVE","summary":"x","findings":[{}]}')]:
        with pytest.raises(ValueError):agy_job.parse_result(value,'gemini-test')
    with pytest.raises(ValueError):agy_job.parse_result(stream()+'\n'+json.dumps({'event':'step_update','step_update':{'step_type':'tool'}}),'gemini-test')


def test_real_auth_copy_is_private_removed_on_exception(tmp_path):
    auth=tmp_path/'auth';auth.write_text('fixture-not-a-token');auth.chmod(0o600)
    with pytest.raises(RuntimeError):
        with agy_job.scratch_home(auth,base=tmp_path) as home:
            copy=home/'.gemini/antigravity-cli/antigravity-oauth-token'
            assert not copy.is_symlink() and copy.read_bytes()==auth.read_bytes()
            assert copy.stat().st_mode&0o777==0o600
            assert (home/'.gemini/config/hooks.json').is_file()
            raise RuntimeError()
    assert not home.exists() and auth.read_text()=='fixture-not-a-token'
    link=tmp_path/'link';link.symlink_to(auth)
    with pytest.raises(ValueError):
        with agy_job.scratch_home(link):pass


def test_unknown_model_group_refuses_instead_of_borrowing_quota():
    assert agy_job.model_group('gemini-3.8-flash-low')=='Gemini Models'
    assert agy_job.model_group('gemini-4-argon-high')=='Gemini 4 Argon'
    with pytest.raises(ValueError):agy_job.model_group('future-model')


def test_stale_or_closed_advisory_does_not_post(tmp_path):
    review={'verdict':'APPROVE','summary':'Test','findings':[]}
    (tmp_path/'review.json').write_text(json.dumps(review))
    head='a'*40
    (tmp_path/'meta.json').write_text(json.dumps({'repo':'example/repo','pr':1,'head':head,'verdict':'APPROVE'}))
    calls=[]
    def run(args,**kw):
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps({'headRefOid':'b'*40,'state':'OPEN'}))
    with pytest.raises(ValueError,match='head moved'):
        agy_job.post_advisory('example/repo',1,head,tmp_path,run=run)
    assert len(calls)==1


def test_zero_quota_refuses_before_spawning_model(tmp_path,monkeypatch):
    from shantytown import agy_usage
    from shantytown.governor import Reading
    auth=tmp_path/'auth';auth.write_text('fixture-only');auth.chmod(0o600)
    monkeypatch.setattr(agy_usage.AgyUsageReader,'read_all',lambda self:{'seven_day':Reading(pct=100,ok=True)})
    monkeypatch.setattr(agy_job.shutil,'which',lambda name:'/fixture/agy')
    monkeypatch.setattr(agy_job.subprocess,'Popen',lambda *args,**kwargs:pytest.fail('exhausted quota spawned a model'))
    with pytest.raises(ValueError,match='exhausted'):
        agy_job.run_review('fixture','gemini-3.8-flash-low',tmp_path/'result',auth=auth,lock_root=tmp_path/'locks')
    assert not (tmp_path/'result/events.ndjson').exists()


def test_declared_agy_review_is_manual_no_retry_and_uses_argv(tmp_path):
    from shantytown import jobs
    spec={'repo':'example/repo','pr':1,'head':'a'*40,'model':'gemini-3.8-flash-low','result_dir':'reviews/one'}
    action=jobs._parse_action(tmp_path/'one.toml',{'agy_review':spec},events=False)
    assert action.kind=='agy-review' and action.command[1:3]==('-m','shantytown.agy_job')
    spec['head']='bad; shell injection'
    with pytest.raises(jobs.JobError):jobs._parse_action(tmp_path/'one.toml',{'agy_review':spec},events=False)


def test_native_refusal_remains_no_verdict_even_with_success_text():
    with pytest.raises(ValueError,match='refusal'):
        agy_job.parse_result(stream(denied_actions=[{'action':'mcp'}]),'gemini-test')
    with pytest.raises(ValueError):agy_job.parse_result('42','gemini-test')


def test_cancelled_job_kills_child_and_removes_temporary_auth(tmp_path,monkeypatch):
    from shantytown import agy_usage
    from shantytown.governor import Reading
    auth=tmp_path/'auth';auth.write_text('fixture-only');auth.chmod(0o600)
    monkeypatch.setattr(agy_usage.AgyUsageReader,'read_all',lambda self:{'seven_day':Reading(pct=0,ok=True)})
    monkeypatch.setattr(agy_job.shutil,'which',lambda name:'/fixture/agy')
    captured={}
    class Child:
        pid=31337
        returncode=None
        def communicate(self,*a,**kw):raise KeyboardInterrupt()
        def poll(self):return self.returncode
        def wait(self,**kw):self.returncode=-9
    def popen(*a,**kw):captured['home']=Path(kw['env']['HOME']);return Child()
    monkeypatch.setattr(agy_job.subprocess,'Popen',popen)
    monkeypatch.setattr(agy_job.os,'killpg',lambda pid,sig:captured.update(killed=pid))
    with pytest.raises(KeyboardInterrupt):
        agy_job.run_review('fixture','gemini-3.8-flash-low',tmp_path/'result',auth=auth,lock_root=tmp_path/'locks')
    assert captured['killed']==31337 and not captured['home'].exists()
    assert auth.read_text()=='fixture-only'


MODEL = 'gemini-3.8-flash-low'


def test_missing_auth_records_failure_without_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_job.subprocess, 'Popen', lambda *a, **kw: pytest.fail('child launched'))
    directory = tmp_path/'result'
    meta = agy_job.run_review('fixture', MODEL, directory, auth=tmp_path/'private-name',
                              lock_root=tmp_path/'locks')
    assert meta == json.loads((directory/'meta.json').read_text())
    assert meta['verdict'] is None and meta['error'] == 'agy credential unavailable'
    assert 'private-name' not in json.dumps(meta)
    assert list(directory.iterdir()) == [directory/'meta.json']


@pytest.mark.parametrize('output', [
    None,
    stream(MODEL, response=None),
    stream(MODEL, response={'private': 'fixture-secret'}),
    stream(MODEL, response=False),
    stream(MODEL, response='fixture-secret'),
    'invalid-json fixture-secret',
    stream(MODEL) + '\n' + stream(MODEL).splitlines()[-1],
    stream(MODEL),
], ids=['missing-auth', 'null', 'object', 'boolean', 'bad-review', 'bad-event', 'duplicate', 'valid'])
def test_advisory_cli_fails_closed(tmp_path, monkeypatch, capsys, output):
    from shantytown import agy_usage
    from shantytown.governor import Reading

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(agy_job.signal, 'signal', lambda *args: None)
    if output is not None:
        auth = tmp_path/'.gemini/antigravity-cli/antigravity-oauth-token'
        auth.parent.mkdir(parents=True)
        auth.write_text('fixture-secret')
        auth.chmod(0o600)
    head = 'a'*40
    directory = tmp_path/'result'
    launches = []
    posts = []

    def view(args, **kwargs):
        assert output is not None
        if args[1] == 'api':
            return 'fixture diff'
        return json.dumps(dict(state='OPEN', headRefOid=head, baseRefOid='b'*40,
                               title='fixture', body=''))

    def launch(args, **kwargs):
        assert output is not None and args[0] == '/fixture/agy'
        launches.append(Path(kwargs['env']['HOME']))
        return SimpleNamespace(returncode=0, poll=lambda: 0,
                               communicate=lambda *a, **kw: (output, 'fixture-secret'))

    monkeypatch.setattr(agy_job.subprocess, 'check_output', view)
    monkeypatch.setattr(agy_job.subprocess, 'Popen', launch)
    monkeypatch.setattr(agy_job.shutil, 'which', lambda name: '/fixture/agy')
    monkeypatch.setattr(agy_usage.AgyUsageReader, 'read_all',
                        lambda self: {'seven_day': Reading(pct=0, ok=True)})
    monkeypatch.setattr(agy_job, 'post_advisory', lambda *args: posts.append(args) or 'posted')
    status = agy_job.main(['--repo', 'example/repo', '--pr', '1', '--head', head,
                           '--model', MODEL, '--result-dir', str(directory), '--post'])
    meta = json.loads((directory/'meta.json').read_text())
    captured = capsys.readouterr()
    assert 'fixture-secret' not in captured.out + captured.err + json.dumps(meta)
    assert str(tmp_path) not in captured.out + captured.err + json.dumps(meta)
    assert len(launches) == int(output is not None)
    assert all(not home.exists() for home in launches)
    if output == stream(MODEL):
        assert status == 0 and meta['verdict'] == 'APPROVE'
        assert (directory/'review.json').is_file() and len(posts) == 1
    else:
        assert status == 1 and meta['verdict'] is None and meta['error']
        assert not (directory/'review.json').exists() and not posts


@pytest.mark.parametrize("remaining", [0, None, 0.5])
def test_private_provider_checks_selected_quota_before_each_review(tmp_path, monkeypatch, remaining):
    import sys

    shared = tmp_path / "shared"
    token = shared / agy_job.TOKEN_PATH
    token.parent.mkdir(parents=True)
    token.write_text("fixture")
    token.chmod(0o600)
    (token.parent / "memory").write_text("shared")
    monkeypatch.setenv("HOME", str(shared))
    model = "gemini-4-argon-high"
    log = tmp_path / "calls"
    binary = tmp_path / "agy"
    binary.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
token = Path.home() / {agy_job.TOKEN_PATH!r}
assert token.read_text() == 'fixture'
assert token.stat().st_mode & 0o777 == 0o600
memory = token.parent / 'memory'
with open({str(log)!r}, 'a') as out:
    print(Path.home(), 'quota' if '/usage' in sys.argv else 'request', file=out)
if '/usage' in sys.argv:
    def group(name, fraction):
        return dict(name=name, buckets=[dict(window='5h', remaining_fraction=fraction,
                                              reset_time='2099-01-01T00:00:00Z')])
    groups = [group('Gemini Models', 1), group('Gemini 4 Argon', {remaining!r})]
    print(json.dumps(dict(status='SUCCESS', num_turns=0,
                          command=dict(name='usage', data=dict(groups=groups)))))
else:
    assert not memory.exists()
    memory.write_text('private')
    print({stream(model)!r})
""")
    binary.chmod(0o700)
    monkeypatch.setattr(agy_job.shutil, "which", lambda name: str(binary))
    homes = []
    for attempt in range(2):
        def review():
            return agy_job.run_review("fixture", model, tmp_path / str(attempt),
                                      lock_root=tmp_path / "locks")

        if remaining:
            assert review()["verdict"] == "APPROVE"
            expected = ["quota", "request", "quota"]
        else:
            with pytest.raises(ValueError, match="exhausted or unknown"):
                review()
            expected = ["quota"]
        calls = [line.rsplit(" ", 1) for line in log.read_text().splitlines()]
        assert [action for _, action in calls] == expected
        home = Path(calls[0][0])
        assert all(Path(path) == home for path, _ in calls)
        assert home not in homes and not home.exists()
        homes.append(home)
        log.unlink()
    assert (token.parent / "memory").read_text() == "shared"
