"""Protected report -> durable enqueue Action, with a private adapter process."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from test_job_review import job  # noqa: F401
from test_review_enqueue import custody  # noqa: F401
from shantytown import cli, config, ephemeral as eph, job_launch, review_enqueue

LINUX_ONLY = pytest.mark.linux_only('enqueue custody on directory FDs')


@pytest.mark.parametrize("fault", [None, "lost", "head", "repo", "pr", "principal", "uid",
                                   "unknown", "null", "malformed", "legacy"])
def test_approve_report_enqueues_exactly_once_through_reaper(custody, monkeypatch, fault):
    root, directory, spec, q, message = custody
    spec.update(controller_root=str(root.resolve()), controller_uid=review_enqueue.os.geteuid())
    rec = dict(name=spec['principal'], job='review', state=eph.LIVE,
               repo=spec['review']['repo'], pr=spec['review']['pr'], head=spec['review']['head'],
               uid_binding={'uid': spec['uid'], 'sha256': 'a' * 64})
    if fault in ("head", "repo", "pr"):
        rec[fault] = {"head": "b" * 40, "repo": "other/project", "pr": 99}[fault]
    if fault != "legacy":
        rec["forge"] = {"unknown": "unsupported", "null": None, "malformed": []}.get(fault, "github")
    if fault == "principal":
        rec["name"] = "eph-review-ffffff"
    if fault == "uid":
        rec["uid_binding"]["uid"] += 1
    eph.write(root, rec)
    from test_pr_auto_merge import Forge
    forge = Forge()
    forge.info["head"]["sha"] = spec["review"]["head"]
    forge.node["headRefOid"] = spec["review"]["head"]
    # Scope and signature are checked by the real job_review.confirmed above;
    # the controller path's native effect is exercised through a local forge.
    attempts = []
    def arm(a, repo, pr, head, **_):
        attempts.append((repo, pr, head))
        if fault == "lost":
            raise TimeoutError("lost acknowledgement")
        from shantytown import pr_auto_merge
        return pr_auto_merge.arm("o/n", 7, head, gh=forge.gh, run=forge.run,
                                 verdict={"approved": True})
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    policy = config.Ephemeral(queue_ttl_minutes=0, review_enqueue_enabled=True,
                             review_enqueue_command=(sys.executable, "unused-adapter"))
    monkeypatch.setattr(cli.config, 'load_or_default', lambda _: (SimpleNamespace(ephemeral=policy), None))
    monkeypatch.setattr(cli, '_panes', lambda _: SimpleNamespace(exists=lambda _: True))
    monkeypatch.setattr(eph, 'live', lambda _: [rec])
    monkeypatch.setattr(eph, 'reap', lambda *a, **kw: [])
    monkeypatch.setattr(job_launch, 'poll', lambda *a: {})
    monkeypatch.setattr(eph, 'apply_mailbox', lambda *a: (message | {'summary': 'approved'}, None))
    monkeypatch.setattr(job_launch, 'load', lambda _: (spec, 'a' * 64))
    monkeypatch.setattr(review_enqueue.job_review, 'connection', lambda: q)
    endings = []
    monkeypatch.setattr(cli, '_spawn_end', lambda *a, **kw: endings.append(a))
    # No board here, and a pass that cannot read one says so in its exit code.
    monkeypatch.setattr('shantytown.unmerged_branches.sweep', lambda *a, **k: [])
    for _ in range(2):
        status = cli._spawn_reap(SimpleNamespace(root=root), quiet=True)
        if fault != "lost":
            assert status == cli.OK
    if fault not in (None, "lost", "legacy"):
        assert not attempts and all(end[2] == "blocked" for end in endings)
        assert len(endings) == 2
        return
    assert attempts == [(rec["repo"], rec["pr"], rec["head"])]
    landing = eph.read(root, rec["name"])["landing"]
    assert landing["head"] == rec["head"]
    if fault == "lost":
        assert landing["state"] == "unproved" and "TimeoutError" in landing["error"]
        return
    assert landing["state"] == "auto-merge"
    assert len(forge.calls) == 1
    assert "--auto" in forge.calls[0]
    assert forge.node["autoMergeRequest"]
    assert not list(directory.glob("*.json"))  # no separate enqueue intent or merge job
    assert len(endings) == 2



@pytest.mark.parametrize('fault', ['off', 'changes', 'unsigned', 'wrong-head', 'controller'])
def test_disabled_or_unproved_report_cannot_call_action(custody, fault):
    root, directory, spec, q, message = custody
    spec.update(controller_root=str(root.resolve()), controller_uid=review_enqueue.os.geteuid())
    rec = dict(name=spec['principal'], job='review', **{k: spec['review'][k] for k in ('repo','pr','head')})
    if fault == 'changes': message['verdict'] = 'request-changes'
    if fault == 'unsigned': message.pop('review')
    if fault == 'wrong-head': rec['head'] = 'b' * 40
    if fault == 'controller': spec['controller_uid'] += 1
    policy = config.Ephemeral(review_enqueue_enabled=fault != 'off')
    def forbidden(_): pytest.fail('unproved report reached Action')
    if fault in ('off', 'changes'):
        assert review_enqueue.report(root, rec, spec, message, policy, quipu=q, action=forbidden) is None
    else:
        with pytest.raises(review_enqueue.IdentityError):
            review_enqueue.report(root, rec, spec, message, policy, quipu=q, action=forbidden)
    assert not list(directory.glob('*.json'))


@LINUX_ONLY
def test_lost_action_reply_never_retries(custody):
    root, directory, spec, q, message = custody
    spec.update(controller_root=str(root.resolve()), controller_uid=review_enqueue.os.geteuid())
    rec = dict(name=spec['principal'], job='review', **{k: spec['review'][k] for k in ('repo','pr','head')})
    calls = []
    def lost(_):
        calls.append('remote enqueue may have happened')
        raise TimeoutError()
    policy = config.Ephemeral(review_enqueue_enabled=True)
    with pytest.raises(TimeoutError):
        review_enqueue.report(root, rec, spec, message, policy, quipu=q, action=lost)
    assert review_enqueue.report(root, rec, spec, message, policy, quipu=q, action=lost)['state'] == 'unknown'
    assert len(calls) == 1


def test_enqueue_config_defaults_off_and_requires_adapter(tmp_path):
    assert config.load(tmp_path).ephemeral.review_enqueue_enabled is False
    path = tmp_path / config.CONFIG_NAME
    for body in ('review_enqueue_enabled = "true"', 'review_enqueue_enabled = true',
                 'review_enqueue_command = ["relative"]'):
        path.write_text('[ephemeral]\n' + body + '\n')
        with pytest.raises(config.ConfigError): config.load(tmp_path)
    path.write_text('[ephemeral]\nreview_enqueue_enabled = true\nreview_enqueue_command = ["/test/native-adapter"]\n')
    assert config.load(tmp_path).ephemeral.review_enqueue_command == ('/test/native-adapter',)


@pytest.mark.parametrize('fault', ['intent', 'attempt', 'state', 'malformed', 'exit'])
def test_action_refuses_unbound_or_unproved_receipt(monkeypatch, fault):
    from subprocess import CompletedProcess
    intent = {'id': 'a' * 64, 'attempt': 'b' * 64, 'candidate': {}}
    result = dict(schema='review-enqueue-action/v1', intent=intent['id'],
                  attempt=intent['attempt'], state='queued', receipt='receipt')
    if fault == 'intent': result['intent'] = 'c' * 64
    if fault == 'attempt': result['attempt'] = 'c' * 64
    if fault == 'state': result['state'] = 'merged'
    stdout = '{' if fault == 'malformed' else json.dumps(result)
    import subprocess
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw:
                        CompletedProcess(a, 1 if fault == 'exit' else 0, stdout, ''))
    with pytest.raises((review_enqueue.IdentityError, ValueError)):
        review_enqueue.EnqueueAction(('/test/adapter',))(intent)
