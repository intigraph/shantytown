"""Bound quiet-shell waits without authorizing process replacement (awy6/8)."""
from argparse import Namespace
from contextlib import nullcontext
from types import SimpleNamespace
import pytest
from shantytown import cli,cycle,codex_shells
from test_cycle_codex_placeholder import card,Panes,screen
from shantytown.runtime import ClaudeRuntime


@pytest.mark.parametrize('reason,needed',[
    ('1 background terminal(s) still running',2),
    ('background shells cannot be read on the codex harness, so zero is not visible',3)])
def test_one_known_or_two_unknown_idle_waits_then_soft_boundary(tmp_path,monkeypatch,reason,needed):
    requests=cycle.Requests(tmp_path);requests.request('worker','checkpoint')
    panes=Panes(screen());runtime=ClaudeRuntime(panes,lambda *a:None)
    monkeypatch.setattr(cli.notify_mod,'unattended_shell_block',lambda *a,**kw:reason)
    for _ in range(needed-1):
        result=cli._automatic_cycle_refusal(card(),'p-worker',panes,runtime,tmp_path,
                     allow_shell_grace=True,advance_shell_grace=True)
        assert result.startswith('shell idle pass: ')
        # A final locked observation cannot advance the grace period.
        assert cli._automatic_cycle_refusal(card(),'p-worker',panes,runtime,tmp_path,
                     allow_shell_grace=True).startswith('shell idle pass: ')
    assert cli._automatic_cycle_refusal(card(),'p-worker',panes,runtime,tmp_path,
                 allow_shell_grace=True,advance_shell_grace=True)==''
    assert requests.pending()['worker']['checkpoint']=='checkpoint'
    assert requests.pending()['worker']['refused'] is None


def test_shell_grace_cannot_authorize_process_replacement(tmp_path,monkeypatch):
    req=cycle.Requests(tmp_path);req.request('worker','checkpoint')
    for _ in range(3):req.shell_idle_pass('worker','1 background terminal(s) still running',advance=True)
    actions=[]
    monkeypatch.setattr(cli.config,'load_or_default',lambda *a:(SimpleNamespace(),None))
    monkeypatch.setattr(cli,'_launch_admission_lock',lambda *a:object())
    monkeypatch.setattr(cli,'_held_admission',lambda *a:nullcontext())
    monkeypatch.setattr(cli,'_restart_cycle',lambda *a:actions.append('restart') or (cli.OK,cycle.RESPAWN))
    result=cli._perform_cycle_locked(Namespace(root=tmp_path),card(),'worker','p-worker',
                                    None,None,cycle.Plan(cycle.RESPAWN,'fixture'),None)
    assert result[0]==cli.REFUSED and actions==[]


def test_replacement_request_never_accumulates_shell_grace(tmp_path):
    req=cycle.Requests(tmp_path);req.request('worker','checkpoint',no_in_place=True)
    assert not req.shell_idle_pass('worker','1 background shell running',advance=True)
    assert 'shell_idle' not in req.pending()['worker']


def test_changed_reason_and_new_request_reset_the_grace(tmp_path):
    req=cycle.Requests(tmp_path);req.request('worker','checkpoint')
    assert not req.shell_idle_pass('worker','1 background shell running',advance=True)
    assert req.shell_idle_pass('worker','1 background shell running',advance=True)
    assert not req.shell_idle_pass('worker','2 background shells running',advance=True)
    req.request('worker','new checkpoint')
    assert not req.shell_idle_pass('worker','2 background shells running',advance=True)


def test_typed_input_still_refuses_after_grace(tmp_path,monkeypatch):
    req=cycle.Requests(tmp_path);req.request('worker','checkpoint')
    for _ in range(3):req.shell_idle_pass('worker','1 background shell running',advance=True)
    panes=Panes(screen(prompt='› unsubmitted input'));runtime=ClaudeRuntime(panes,lambda *a:None)
    monkeypatch.setattr(codex_shells,'count',lambda *a:pytest.fail('input guard must precede shell RPC'))
    assert cli._automatic_cycle_refusal(card(),'p-worker',panes,runtime,tmp_path,
                                      allow_shell_grace=True,advance_shell_grace=True)


def test_real_automatic_entry_preserves_request_for_one_shell_wait(tmp_path,monkeypatch):
    import json
    from test_cycle_fetch_timeout import world
    args,_,_,card_path,requests,actions=world(tmp_path,monkeypatch)
    metadata=json.loads(card_path.read_text());metadata['harness']='codex';card_path.write_text(json.dumps(metadata))
    args._automatic_cycle=True
    panes=Panes(screen());runtime=ClaudeRuntime(panes,lambda *a:None)
    monkeypatch.setattr(cli,'_panes',lambda *a:panes)
    monkeypatch.setattr(cli,'_runtime',lambda *a:runtime)
    monkeypatch.setattr(codex_shells,'count',lambda *a:1)
    def reached(*a,**kw):raise RuntimeError('ordinary Git guard reached')
    monkeypatch.setattr(cli,'_agent_trees',reached)
    assert cli._cmd_cycle(args)==cli.CANNOT_TELL
    assert requests.pending()['worker']['refused'] is None
    assert requests.pending()['worker']['shell_idle']['passes']==1
    with pytest.raises(RuntimeError,match='ordinary Git guard reached'):cli._cmd_cycle(args)
    assert actions==[]
