from copy import deepcopy
import pytest
from shantytown.pr_binding import Registry, primary, register, reconcile
from shantytown.pr_preflight import Refused, Indeterminate

BOARD='https://seeds.example/project/test'
class Forge:
    def __init__(self):
        self.pull={'head':'a'*40,'body':'Bead: project-abc','state':'open','draft':False}
        self.messages=[]; self.writes=[]; self.lose=None
    def read(self,*args): return deepcopy(self.pull)
    def comments(self,*args): return list(self.messages)
    def comment(self,repo,number,text,before_send):
        before_send()
        self.messages.append(text); self.writes.append('comment')
        if self.lose=='comment': raise TimeoutError()
    def close(self,*args):
        self.pull['state']='closed'; self.writes.append('close')
        if self.lose=='close': raise TimeoutError()
    def draft(self,*args):
        self.pull['draft']=True; self.writes.append('draft')
        if self.lose=='draft': raise TimeoutError()

@pytest.fixture
def setup(tmp_path):
    r=Registry(tmp_path/'registry',BOARD); f=Forge()
    item={'id':'project-abc','assignee':'alice','status':'in_progress','notes':'private reason'}
    read=lambda bead:deepcopy(item)
    register(r,'example/project',1,'alice',BOARD,read,f)
    return r,f,item,read

@pytest.mark.parametrize('body',['',None,'Bead: project-abc\nBead: project-abc',
 'Bead: invalid','mentions project-abc without marker','Bead: project--abc','Bead: project-abc-'])
def test_primary_refuses(body):
    with pytest.raises(Refused):primary(body)

@pytest.mark.parametrize('item',['project-abc','project-abc.2','project-docs-page-2sv','project-docs-page.2'])
def test_primary_accepts(item):
    assert primary('text\n\nBead: '+item+'\n')==item

@pytest.mark.parametrize('state,action',[('deferred','draft'),('closed','close')])
def test_lifecycle_once_with_private_reason(setup,state,action):
    r,f,item,read=setup;item['status']=state;item['close_reason']='private close'
    assert len(reconcile(r,BOARD,read,f))==1
    assert f.writes==['comment',action]
    assert 'private' not in f.messages[0]
    assert reconcile(r,BOARD,read,f)==[]
    assert f.writes==['comment',action]
    assert (r.root/'registry.json').stat().st_mode & 0o077 == 0

@pytest.mark.parametrize('lost',['comment','close','draft'])
def test_lost_response_reconciles_no_duplicate_write(setup,lost):
    r,f,item,read=setup;item['status']='deferred' if lost=='draft' else 'closed'
    item['close_reason']='private close';f.lose=lost
    with pytest.raises(Indeterminate):reconcile(r,BOARD,read,f)
    f.lose=None
    restarted=Registry(r.root,BOARD)
    reconcile(restarted,BOARD,read,f)
    assert f.writes.count('comment')==1
    assert f.writes.count('draft' if lost=='draft' else 'close')==1

@pytest.mark.parametrize('change',[{'assignee':'bob'},{'status':'mystery'},
 {'status':'closed','close_reason':None},{'id':'project-other'}])
def test_bad_board_state_performs_zero_writes(setup,change):
    r,f,item,read=setup;item.update(change)
    with pytest.raises(Refused):reconcile(r,BOARD,read,f)
    assert f.writes==[]

@pytest.mark.parametrize('change',[{'head':'b'*40},{'body':'Bead: project-other'},
 {'draft':None},{'head':{}},{'state':'mystery'}])
def test_changed_pr_refuses_zero_writes(setup,change):
    r,f,item,read=setup;item['status']='deferred';f.pull.update(change)
    with pytest.raises(Refused):reconcile(r,BOARD,read,f)
    assert f.writes==[]

def test_wrong_board_and_registry_identity(setup):
    r,f,item,read=setup
    with pytest.raises(Refused):reconcile(r,'different',read,f)
    with pytest.raises(Refused):
        with Registry(r.root,'different').locked():pass
    assert f.writes==[]

def test_event_cannot_close_current_open_bead(setup):
    r,f,item,read=setup
    assert reconcile(r,BOARD,read,f)==[] and f.writes==[]

def test_register_refuses_closed_or_other_owner(tmp_path):
    r=Registry(tmp_path/'registry',BOARD);f=Forge()
    for item in [{'id':'project-abc','assignee':'bob','status':'open'},
                 {'id':'project-abc','assignee':'alice','status':'closed'}]:
        with pytest.raises(Refused):register(r,'example/project',1,'alice',BOARD,lambda _:item,f)
    assert f.writes==[]

def test_changed_pending_reason_held(setup):
    r,f,item,read=setup;item['status']='closed';item['close_reason']='one';f.lose='comment'
    with pytest.raises(Indeterminate):reconcile(r,BOARD,read,f)
    item['close_reason']='two';f.lose=None
    with pytest.raises(Refused):reconcile(r,BOARD,read,f)
    assert f.writes==['comment']

def test_github_draft_uses_graphql_and_never_merge(monkeypatch):
    from shantytown.pr_binding import GitHubAdapter
    f=GitHubAdapter();calls=[]
    def api(path,body=None,method=None):
        calls.append((path,body,method))
        if body is None:
            return {'head':{'sha':'a'*40},'body':'Bead: project-abc',
                    'state':'open','draft':False,'node_id':'PR_node'}
        return {'data':{}}
    monkeypatch.setattr(f,'api',api)
    f.draft('example/project',1)
    assert calls[1][0]=='graphql'
    assert 'convertPullRequestToDraft' in calls[1][1]['query']
    assert calls[1][1]['variables']=={'id':'PR_node'}
    assert not hasattr(f,'merge')

def test_seeds_reader_refuses_route_drift_and_reads_known_id(monkeypatch):
    from shantytown.pr_binding import SeedsReader
    calls=[]
    def command(self,*args):
        calls.append(args)
        if args[0]=='where':return {'mode':'remote','graph':BOARD,'quipu_url':'https://graph.example'}
        return [{'id':'project-abc','assignee':'alice','status':'open'}]
    monkeypatch.setattr(SeedsReader,'command',command)
    read=SeedsReader('https://graph.example',BOARD)
    assert read('project-abc')['id']=='project-abc'
    assert calls==[('where','--json'),('show','project-abc','--json')]
    with pytest.raises(Refused):SeedsReader('https://different.example',BOARD)


def test_bad_post_response_cli_stays_indeterminate(setup,monkeypatch,capsys):
    from shantytown import pr_binding as p
    r,f,item,read=setup;item['status']='closed';item['close_reason']='private';f.lose='close'
    monkeypatch.setattr(p,'SeedsReader',lambda *args:read)
    monkeypatch.setattr(p,'GitHubAdapter',lambda:f)
    assert p.main(['--registry',str(r.root),'--quipu','https://graph.example',
                   '--graph',BOARD,'reconcile'])==2
    assert 'indeterminate' in capsys.readouterr().out
    assert f.writes==['comment','close']

@pytest.mark.parametrize('status,owner,draft',[('closed','alice',False),
 ('open','bob',False)])
def test_bound_creator_owner_gate_before_forge_call(tmp_path,status,owner,draft):
    from shantytown.pr_binding import create_bound
    r=Registry(tmp_path/'registry',BOARD);f=Forge()
    item={'id':'project-abc','assignee':owner,'status':status}
    with pytest.raises(Refused):
        create_bound(r,'example/project','unused','project-abc','alice',BOARD,
                     lambda _:item,f,'title','body',[],draft=draft)
    assert f.writes==[]

def test_bound_creator_lost_response_never_replays(tmp_path,monkeypatch):
    from shantytown.pr_binding import create_bound
    from shantytown import pr_preflight as pre
    r=Registry(tmp_path/'registry',BOARD);f=Forge();f.api=lambda *args:None
    item={'id':'project-abc','assignee':'alice','status':'open'}
    monkeypatch.setattr(pre,'candidate',lambda *args:{'head':'a'*40,'head_ref':'branch'})
    writes=[]
    def lost(*args,**kw):writes.append('post');raise Indeterminate('lost')
    monkeypatch.setattr(pre,'run',lost)
    for _ in range(2):
        with pytest.raises(Indeterminate):
            create_bound(r,'example/project','unused','project-abc','alice',BOARD,
                         lambda _:item,f,'title','body',[])
    assert writes==['post']

def test_bound_creator_post_commit_binding_failure_indeterminate(tmp_path,monkeypatch):
    from shantytown import pr_binding as binding
    from shantytown import pr_preflight as pre
    r=Registry(tmp_path/'registry',BOARD);f=Forge();f.api=lambda *args:None
    item={'id':'project-abc','assignee':'alice','status':'open'}
    monkeypatch.setattr(pre,'candidate',lambda *args:{'head':'a'*40,'head_ref':'branch'})
    monkeypatch.setattr(pre,'run',lambda *args,**kw:{'number':1,'created':'https://github.com/example/project/pull/1'})
    def fail(*args):raise Refused('bead changed after create')
    monkeypatch.setattr(binding,'register',fail)
    with pytest.raises(Indeterminate):
        binding.create_bound(r,'example/project','unused','project-abc','alice',BOARD,
                             lambda _:item,f,'title','body',[])
    with r.locked() as data:assert len(data['creates'])==1

def test_manual_register_reconciles_matching_pending_create(setup):
    r,f,item,read=setup
    with r.locked() as data:
        data['creates']={'key':{'repo':'example/project','bead':'project-abc',
                               'author':'alice','head':'a'*40,'branch':'branch'}}
        r.save(data)
    register(r,'example/project',1,'alice',BOARD,read,f)
    with r.locked() as data:assert data['creates']=={}
    assert f.writes==[]

def test_registry_corruption_refuses_before_forge_write(setup):
    import json
    r,f,item,read=setup;item['status']='deferred'
    p=r.root/'registry.json';value=json.loads(p.read_text())
    value['bindings']['example/project#1']['head']={}
    p.write_text(json.dumps(value))
    with pytest.raises(Refused):reconcile(r,BOARD,read,f)
    assert f.writes==[]

def test_disabled_job_parses_and_never_sends_event_body_to_shell():
    from pathlib import Path
    from shantytown.jobs import parse
    import tomllib
    path=Path(__file__).parents[1]/'examples/pr-policy/bead-lifecycle.toml'
    job=parse(path,tomllib.loads(path.read_text()))
    assert not job.enabled and job.retry_max==0
    assert job.trigger.kind=='on'
    assert job.action.kind=='exec'
    assert job.action.command[:3]==('python3','-m','shantytown.pr_binding')
    assert all('{{' not in part for part in job.action.command)


def test_lost_comment_absent_read_holds_across_restart_then_positive(setup):
    r,f,item,read=setup;item.update(status='closed',close_reason='private')
    f.lose='comment';visible=[False]
    f.comments=lambda *args:list(f.messages) if visible[0] else []
    with pytest.raises(Indeterminate):reconcile(r,BOARD,read,f)
    f.lose=None
    restarted=Registry(r.root,BOARD)
    with pytest.raises(Indeterminate):reconcile(restarted,BOARD,read,f)
    assert f.writes==['comment']
    visible[0]=True
    assert len(reconcile(restarted,BOARD,read,f))==1
    assert f.writes==['comment','close']


@pytest.mark.parametrize('action',['close','draft'])
def test_lost_state_absent_read_holds_across_restart_then_positive(setup,action):
    r,f,item,read=setup
    item.update(status='closed' if action=='close' else 'deferred',close_reason='private')
    before=deepcopy(f.pull);visible=[False];f.lose=action
    f.read=lambda *args:deepcopy(f.pull if visible[0] or action not in f.writes else before)
    with pytest.raises(Indeterminate):reconcile(r,BOARD,read,f)
    f.lose=None
    restarted=Registry(r.root,BOARD)
    with pytest.raises(Indeterminate):reconcile(restarted,BOARD,read,f)
    assert f.writes==['comment',action]
    visible[0]=True
    assert len(reconcile(restarted,BOARD,read,f))==1
    assert f.writes==['comment',action]


@pytest.mark.parametrize('action',['comment','close','draft'])
def test_attempt_is_durable_before_external_write(setup,action):
    import json
    r,f,item,read=setup
    item.update(status='deferred' if action=='draft' else 'closed',close_reason='private')
    original=getattr(f,action);seen=[]
    def write(*args,**kwargs):
        if 'before_send' in kwargs: kwargs.pop('before_send')(); kwargs['before_send']=lambda:None
        pending=json.loads((r.root/'registry.json').read_text())['bindings']['example/project#1']['pending']
        assert action in pending['attempted'];seen.append(action)
        return original(*args,**kwargs)
    setattr(f,action,write)
    reconcile(r,BOARD,read,f)
    assert seen==[action]


def test_legacy_pending_intent_absence_refuses_and_positive_reads_complete(setup):
    r,f,item,read=setup;item.update(status='closed',close_reason='private');f.lose='comment'
    with pytest.raises(Indeterminate):reconcile(r,BOARD,read,f)
    with r.locked() as data:
        del data['bindings']['example/project#1']['pending']['attempted'];r.save(data)
    message=f.messages.pop();f.lose=None
    with pytest.raises(Indeterminate):reconcile(Registry(r.root,BOARD),BOARD,read,f)
    assert f.writes==['comment']
    f.messages.append(message);f.pull['state']='closed'
    assert len(reconcile(Registry(r.root,BOARD),BOARD,read,f))==1
    assert f.writes==['comment']


@pytest.mark.parametrize('attempted',[None,True,['other'],['comment','comment']])
def test_malformed_attempt_journal_refuses_before_more_writes(setup,attempted):
    r,f,item,read=setup;item.update(status='closed',close_reason='private');f.lose='comment'
    with pytest.raises(Indeterminate):reconcile(r,BOARD,read,f)
    with r.locked() as data:
        data['bindings']['example/project#1']['pending']['attempted']=attempted;r.save(data)
    with pytest.raises(Refused):reconcile(Registry(r.root,BOARD),BOARD,read,f)
    assert f.writes==['comment']


@pytest.mark.parametrize('status,reviewer,cap', [
    ('deferred', None, None), ('open', 'alice', 1), ('open', 'bob', 1),
])
def test_bound_creator_queue_uncertainty_and_deferred_are_draft_advice(tmp_path, monkeypatch, status, reviewer, cap):
    from shantytown import pr_binding as binding, pr_preflight as pre
    r = Registry(tmp_path/'registry', BOARD); f = Forge(); f.api = lambda *args: None
    item = {'id': 'project-abc', 'assignee': 'alice', 'status': status}
    monkeypatch.setattr(pre, 'candidate', lambda *args: {'head': 'a'*40, 'head_ref': 'branch'})
    calls = []
    def created(*args, **kwargs):
        calls.append(kwargs)
        return {'number': 1, 'created': 'https://github.com/example/project/pull/1'}
    monkeypatch.setattr(pre, 'run', created)
    monkeypatch.setattr(binding, 'register', lambda *args: None)
    result = binding.create_bound(r, 'example/project', 'unused', 'project-abc', 'alice',
                                  BOARD, lambda _: item, f, 'title', 'body', [],
                                  reviewer=reviewer, cap=cap)
    assert result['number'] == 1 and len(calls) == 1 and calls[0]['draft']
    with r.locked() as data:
        assert not data['creates']


class TwoPulls:
    """A fake GitHub behind the real adapter: two bound pull requests."""
    def __init__(self, tmp_path, *, status='closed', lose=()):
        from shantytown.pr_binding import GitHubAdapter
        self.forge=GitHubAdapter(); self.forge.api=self.api
        self.pulls={n:{'head':{'sha':'a'*40},'body':f'Bead: project-abc.{n}','state':'open',
                       'draft':False,'node_id':f'PR_{n}'} for n in (1,2)}
        self.comments={1:[],2:[]}; self.writes=[]; self.lose=set(lose)
        self.items={f'project-abc.{n}':{'id':f'project-abc.{n}','assignee':'alice',
                                       'status':'open','notes':'n','close_reason':'r'} for n in (1,2)}
        self.registry=Registry(tmp_path/'registry',BOARD)
        for n in (1,2): register(self.registry,'example/project',n,'alice',BOARD,self.read,self.forge)
        for item in self.items.values(): item['status']=status
    def read(self,bead): return deepcopy(self.items[bead])
    def api(self,path,body=None,method=None):
        if path=='repos/example/project': return {'id':7,'full_name':'example/project'}
        if path=='graphql':
            n=int(body['variables']['id'][-1]); self.pulls[n]['draft']=True
            self.writes.append(('draft',n)); return {}
        n=int(path.split('/')[4].split('?')[0])
        if '/comments' not in path:
            if body: self.pulls[n].update(body); self.writes.append(('close',n))
            return deepcopy(self.pulls[n])
        if body is None: return [{'body':text} for text in self.comments[n]]
        self.writes.append(('comment',n))
        if n in self.lose: raise TimeoutError()
        self.comments[n].append(body['body']); return {}
    def run(self): return reconcile(self.registry,BOARD,self.read,self.forge)
    def journal(self):
        with self.registry.locked() as data: return deepcopy(data['bindings'])


def refusing(monkeypatch, tool, times=1):
    """Yupana refuses the first `times` texts; the list shows every text it saw."""
    from shantytown import github_publication as publication
    permit=publication.subprocess.run; seen=[]
    def run(argv,**kwargs):
        seen.append(kwargs['input'])
        if len(seen)<=times: return type('Reply',(),{'returncode':1,'stdout':b''})()
        return permit(argv,**kwargs)
    monkeypatch.setattr(publication.subprocess,'run',run)
    return seen


@pytest.mark.parametrize('status,action',[('closed','close'),('deferred','draft')])
def test_one_refused_notice_costs_only_itself(tmp_path,monkeypatch,publication_tool,status,action):
    f=TwoPulls(tmp_path,status=status); seen=refusing(monkeypatch,publication_tool)
    with pytest.raises(Refused,match='#1') as refused: f.run()
    assert not isinstance(refused.value,Indeterminate)
    # The second pull request is reached, and the first is not closed unannounced.
    assert f.writes==[('comment',2),(action,2)]
    assert f.journal()['example/project#1']['pending'] is None
    assert [row['bead'] for row in f.run()]==['project-abc.1']
    assert f.writes==[('comment',2),(action,2),('comment',1),(action,1)]
    assert f.run()==[] and len(seen)==3


def test_a_refused_notice_does_not_pin_the_work_item(tmp_path,monkeypatch,publication_tool):
    f=TwoPulls(tmp_path); refusing(monkeypatch,publication_tool)
    with pytest.raises(Refused): f.run()
    f.items['project-abc.1']['status']='in_progress'
    assert f.run()==[]
    assert ('comment',1) not in f.writes


def test_unknown_notice_outcome_is_never_sent_or_asked_again(tmp_path,monkeypatch,publication_tool):
    f=TwoPulls(tmp_path,lose=[1]); seen=refusing(monkeypatch,publication_tool,times=0)
    for _ in range(3):
        with pytest.raises(Indeterminate): f.run()
    assert f.writes==[('comment',1)] and len(seen)==1
    assert f.journal()['example/project#1']['pending']['attempted']==['comment']


def test_refusal_is_still_named_when_a_later_binding_stops_the_pass(
        tmp_path,monkeypatch,publication_tool,capsys):
    from shantytown import pr_binding as p
    f=TwoPulls(tmp_path,lose=[2]); refusing(monkeypatch,publication_tool)
    monkeypatch.setattr(p,'SeedsReader',lambda *args:f.read)
    monkeypatch.setattr(p,'GitHubAdapter',lambda:f.forge)
    command=['--registry',str(f.registry.root),'--quipu','https://graph.example','--graph',BOARD,'reconcile']
    assert p.main(command)==2
    import json
    said=json.loads(capsys.readouterr().out)
    assert said['outcome']=='indeterminate'
    assert list(said['refused_notices'])==['example/project#1']


def test_lifecycle_without_yupana_is_unchanged(tmp_path):
    f=TwoPulls(tmp_path)
    assert len(f.run())==2
    assert f.writes==[('comment',1),('close',1),('comment',2),('close',2)]
