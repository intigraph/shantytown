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


def weekly(reader, pct=0):
    from shantytown.governor import Reading, SEVEN_DAY

    now = reader.now()
    return {SEVEN_DAY: Reading(pct=pct, at=now, reset_at=now + 600,
                               source="agy_usage", limit_id=reader.limit_id)}


def test_zero_quota_refuses_before_spawning_model(tmp_path,monkeypatch):
    from shantytown import agy_usage
    auth=tmp_path/'auth';auth.write_text('fixture-only');auth.chmod(0o600)
    monkeypatch.setattr(agy_usage.AgyUsageReader,'read_all',lambda self: weekly(self, 100))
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
    auth=tmp_path/'auth';auth.write_text('fixture-only');auth.chmod(0o600)
    monkeypatch.setattr(agy_usage.AgyUsageReader,'read_all',weekly)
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


@pytest.mark.parametrize('output, marker', [
    (None, ''),
    (stream(MODEL, response=None), ''),
    (stream(MODEL, response={'private': 'fixture-secret'}), ''),
    (stream(MODEL, response=False), ''),
    (stream(MODEL, response='fixture-secret'), ''),
    ('invalid-json fixture-secret', ''),
    (stream(MODEL) + '\n' + stream(MODEL).splitlines()[-1], ''),
    (stream(MODEL), ''),
    (stream(MODEL), 'HTTP 429'),
    (stream(MODEL), 'AGY_ERROR RESOURCE_EXHAUSTED 429'),
], ids=['missing-auth', 'null', 'object', 'boolean', 'bad-review', 'bad-event', 'duplicate', 'valid',
        'http-429', 'resource-429'])
def test_advisory_cli_fails_closed(tmp_path, monkeypatch, capsys, output, marker):
    from shantytown import agy_usage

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
    inputs = []

    def view(args, **kwargs):
        assert output is not None
        if args[1] == 'api':
            return 'fixture diff'
        return json.dumps(dict(state='OPEN', headRefOid=head, baseRefOid='b'*40,
                               title='fixture', body=''))

    def launch(args, **kwargs):
        assert output is not None and args[0] == '/fixture/agy'
        launches.append(Path(kwargs['env']['HOME']))

        def communicate(message, **kwargs):
            inputs.extend(message.splitlines())
            return output, f'fixture-secret\n{marker}\n'

        return SimpleNamespace(returncode=0, poll=lambda: 0, communicate=communicate)

    monkeypatch.setattr(agy_job.subprocess, 'check_output', view)
    monkeypatch.setattr(agy_job.subprocess, 'Popen', launch)
    monkeypatch.setattr(agy_job.shutil, 'which', lambda name: '/fixture/agy')
    monkeypatch.setattr(agy_usage.AgyUsageReader, 'read_all',
                        weekly)
    monkeypatch.setattr(agy_job, 'post_advisory', lambda *args: posts.append(args) or 'posted')
    status = agy_job.main(['--repo', 'example/repo', '--pr', '1', '--head', head,
                           '--model', MODEL, '--result-dir', str(directory), '--post'])
    meta = json.loads((directory/'meta.json').read_text())
    captured = capsys.readouterr()
    assert 'fixture-secret' not in captured.out + captured.err + json.dumps(meta)
    assert str(tmp_path) not in captured.out + captured.err + json.dumps(meta)
    assert len(launches) == len(inputs) == int(output is not None)
    assert all(not home.exists() for home in launches)
    if marker:
        assert '429' in meta.get('error', '')
    if output == stream(MODEL) and not marker:
        assert status == 0 and meta['verdict'] == 'APPROVE'
        assert (directory/'review.json').is_file() and len(posts) == 1
    else:
        assert status == 1 and meta['verdict'] is None and meta['error']
        assert not (directory/'review.json').exists() and not posts


def test_two_reviews_discard_local_state_and_keep_events(tmp_path, monkeypatch):
    from shantytown import agy_usage

    parent = tmp_path / "parent"
    auth = parent / agy_job.TOKEN_PATH
    auth.parent.mkdir(parents=True)
    auth.write_text("synthetic credential")
    auth.chmod(0o600)
    sentinel = auth.with_name("recall")
    sentinel.write_text("parent only")
    for key in ("HOME", "TMPDIR", "XDG_RUNTIME_DIR", "XDG_STATE_HOME", "AGY_ENABLE_SHARED_SERVER"):
        monkeypatch.setenv(key, str(parent))
    monkeypatch.setattr(agy_job.shutil, "which", lambda name: "/fixture/agy")
    monkeypatch.setattr(agy_usage.AgyUsageReader, "read_all",
                        weekly)
    homes = []

    def launch(argv, *, cwd, env, **kwargs):
        assert set(env) == {"HOME", "PATH", "TMPDIR", "XDG_RUNTIME_DIR"}
        home = Path(env["HOME"])
        assert home != parent and home not in homes and cwd.parent == home
        homes.append(home)
        token = home / agy_job.TOKEN_PATH
        assert token.read_bytes() == auth.read_bytes() and not token.samefile(auth)
        for directory in (token.parent, Path(env["TMPDIR"]), Path(env["XDG_RUNTIME_DIR"])):
            assert directory.resolve().is_relative_to(home.resolve())
            marker = directory / "recall"
            assert not marker.exists()
            marker.write_text("job only")
        return SimpleNamespace(returncode=0, poll=lambda: 0,
                               communicate=lambda *a, **kw: (stream(MODEL), "diagnostic"))

    monkeypatch.setattr(agy_job.subprocess, "Popen", launch)
    for index in range(2):
        result = tmp_path / str(index)
        agy_job.run_review("fixture", MODEL, result, lock_root=tmp_path / "locks")
        assert not homes[index].exists()
    assert sentinel.read_text() == "parent only"
    for index in range(2):
        result = tmp_path / str(index)
        assert (result / "events.ndjson").read_text() == stream(MODEL)
        assert (result / "stderr.txt").read_text() == "diagnostic"
        assert json.loads((result / "meta.json").read_text())["verdict"] == "APPROVE"


@pytest.mark.parametrize("name", ["tmp", "run"])
def test_review_refuses_shared_scratch_directory(tmp_path, name):
    from shantytown.agy import review_environment

    home = tmp_path / "home"
    home.mkdir()
    (home / name).symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(FileExistsError):
        review_environment(home, "/usr/bin:/bin")


def test_funded_probe_replacing_staged_token_prevents_launch(tmp_path, monkeypatch):
    from shantytown import agy_usage

    auth = tmp_path / 'auth'
    auth.write_text('fixture-only')
    auth.chmod(0o600)
    directory = tmp_path / 'result'
    probes = []

    def replace(args, *, env, **kwargs):
        staged = Path(env['HOME']) / agy_job.TOKEN_PATH
        assert staged.read_bytes() == auth.read_bytes()
        replacement = staged.with_suffix('.new')
        replacement.write_text('other-account')
        replacement.chmod(0o600)
        replacement.replace(staged)
        probes.append(staged)

    def funded(reader):
        reader.run(['agy', '-p', '/usage'])
        return weekly(reader)

    monkeypatch.setattr(agy_job.shutil, 'which', lambda name: '/fixture/agy')
    monkeypatch.setattr(agy_job.subprocess, 'run', replace)
    monkeypatch.setattr(agy_usage.AgyUsageReader, 'read_all', funded)
    monkeypatch.setattr(agy_job.subprocess, 'Popen', lambda *a, **kw: pytest.fail('model started'))
    meta = agy_job.run_review('fixture', MODEL, directory, auth=auth, lock_root=tmp_path/'locks')
    assert len(probes) == 1 and not probes[0].exists()
    assert meta['verdict'] is None and 'credential' in meta['error']
    assert not (directory / 'review.json').exists()
