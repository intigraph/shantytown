"""A pending CI check belongs to GitHub after an exact-head approval."""
import json
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from forge_fixtures import FORGEJO
from test_ephemeral import store  # noqa: F401

from shantytown import cli, ephemeral as eph, pr_auto_merge as auto, pr_events as pe

HEAD = 'a' * 40
_budgeted_gh = cli._gh_json


def no_open_prs(path):
    # The drain also discovers repair work; these admission tests have none.
    if path == 'repos/o/n/pulls/7':
        return {}  # No fresh evidence to reopen a settled admission.
    assert path == 'repos/o/n/pulls?state=open&per_page=100&page=1'
    return []


class Forge:
    def __init__(self):
        self.info = dict(number=7, node_id='PR_1', state='open', draft=False, author_association='MEMBER',
                         base={'ref': 'main', 'sha': 'c'*40, 'repo': {'full_name': 'o/n'}},
                         head={'sha': HEAD, 'repo': {'full_name': 'o/n'}}, user={'login': 'author'},
                         changed_files=1, labels=[])
        self.changed = [{'filename': 'src/lib.rs', 'status': 'modified'}]
        self.settings = {"allow_auto_merge": True}
        self.rules = []
        self.protection = {"required_status_checks": {"contexts": ["test"]}, "enforce_admins": {"enabled": True}}
        self.reviews = []
        self.issue_comments = []
        self.node = dict(id='PR_1', number=7, baseRefName='main', state='OPEN', merged=False, headRefOid=HEAD,
                         isInMergeQueue=False, mergeQueueEntry=None, autoMergeRequest=None)
        self.calls = []
        self.after = 'auto'

    def gh(self, path):
        if path == 'repos/o/n': return self.settings
        if path == 'repos/o/n/rules/branches/main': return self.rules
        if path == 'repos/o/n/branches/main/protection': return self.protection
        if path.endswith('/reviews?per_page=100'):
            return self.reviews
        if path.startswith('repos/o/n/issues/') and '/events?' in path:
            return []                                         # nobody ever set the hold label
        if path.startswith('repos/o/n/issues/') and path.endswith('/comments?per_page=100'):
            return self.issue_comments
        if path.startswith('repos/o/n/pulls/7/files?per_page=100&page='):
            page = int(path.rsplit('=', 1)[1])
            return self.changed[(page - 1) * 100:page * 100]
        assert path == 'repos/o/n/pulls/7'  # no CI reads: pending is admissible
        return {**self.info, "auto_merge": self.info.get("auto_merge", self.node["autoMergeRequest"])}

    def run(self, argv, **kw):
        if argv[1:3] == ['pr', 'merge']:
            self.calls.append(argv)
            assert '--admin' not in argv
            assert argv[argv.index('--match-head-commit') + 1] == self.info['head']['sha']
            if self.after == 'auto': self.node['autoMergeRequest'] = {'enabledAt': 'now'}
            elif self.after == 'queue': self.node.update(isInMergeQueue=True, mergeQueueEntry={'id': 'MQ_1'})
            elif self.after == 'merged': self.node.update(state='MERGED', merged=True, mergeCommit={'oid': 'b'*40})
            elif self.after == 'moved': self.node['headRefOid'] = 'b'*40
            elif self.after == 'lost': raise TimeoutError('unknown remote outcome')
            elif self.after == 'refused': return CompletedProcess(argv, 1, '', 'policy refused')
            return CompletedProcess(argv, 0, '', '')
        assert argv[1:3] == ['api', 'graphql']
        return CompletedProcess(argv, 0, json.dumps({'data': {'repository': {
            'nameWithOwner': 'o/n', 'pullRequest': self.node}}}), '')

    def arm(self, **kw):
        return auto.arm('o/n', 7, HEAD, gh=self.gh, run=self.run, **kw)


@pytest.mark.parametrize('after,state', [('auto', 'auto-merge'), ('queue', 'enqueued'), ('merged', 'merged')])
def test_pending_ci_is_handed_to_github_and_readback_distinguishes_outcomes(after, state):
    f = Forge(); f.after = after
    assert f.arm(verdict={'approved': True})[0] == state
    assert '--auto' in f.calls[0]
    assert len(f.calls) == 1
    assert f.arm(verdict={'approved': True})[0] == state
    assert len(f.calls) == 1


@pytest.mark.parametrize('fault', ['head', 'draft', 'closed', 'external', 'no-review', 'veto', 'signed-veto', 'partial', 'hold'])
def test_unapproved_or_stale_target_never_arms(fault):
    f = Forge(); proof = {'approved': True}
    if fault == 'head': f.info['head']['sha'] = 'b'*40
    elif fault == 'draft': f.info['draft'] = True
    elif fault == 'closed': f.info['state'] = 'closed'
    elif fault == 'external': f.info['author_association'] = 'NONE'
    elif fault == 'no-review': proof = None
    elif fault == 'signed-veto': proof['blocking'] = ['review']
    elif fault == 'partial': f.reviews = [{}] * 100
    elif fault == 'hold': f.info['labels'] = [{'name': 'hold'}]
    elif fault == 'veto': f.reviews = [{'state': 'CHANGES_REQUESTED', 'user': {'login': 'peer'}}]
    with pytest.raises(eph.Refused): f.arm(verdict=proof)
    assert f.calls == []


def test_none_mode_needs_no_verdict_but_retains_veto_and_new_head_checks():
    f = Forge()
    assert f.arm(review_mode='none')[0] == 'auto-merge'
    f.info['head']['sha'] = 'b'*40
    with pytest.raises(eph.Refused, match='head moved'): f.arm(review_mode='none')
    assert len(f.calls) == 1


@pytest.mark.parametrize('after', ['unarmed', 'moved', 'lost', 'refused'])
def test_lost_reply_and_zero_exit_without_readback_never_claim_acceptance(after):
    f = Forge(); f.after = after
    with pytest.raises((eph.Refused, TimeoutError)): f.arm(verdict={'approved': True})
    assert len(f.calls) == 1  # no retry inside the effectful call


def test_dry_run_never_calls_effect_or_readback():
    f = Forge()
    assert f.arm(review_mode='none', dry_run=True)[0] == 'dry-run'
    assert f.calls == []


@pytest.mark.parametrize('repo', ['intigraph/quipu', 'legacy-owner/quipu'])
@pytest.mark.parametrize('path', ['scripts/ci/change-class.py', 'ci/change-classes.yml'])
@pytest.mark.parametrize('rename', [False, True])
def test_quipu_classifier_authority_cannot_arm_even_with_approval_or_none_mode(repo, path, rename, monkeypatch):
    # A renamed repository is recognised through the deployment's
    # [operator] repository_aliases, never a name built into source.
    from shantytown import config, operator_policy
    monkeypatch.setattr(operator_policy, '_load', lambda root=None: (config.OperatorPolicy(
        repository_aliases=(('legacy-owner/quipu', 'intigraph/quipu'),)), None))
    f = Forge(); f.info.update(changed_files=1)
    f.info['base']['sha'] = 'b'*40
    files = [{'filename': 'docs/moved.md' if rename else path,
              'status': 'renamed' if rename else 'modified'}]
    if rename: files[0]['previous_filename'] = path
    def gh(endpoint):
        if '/files?' in endpoint: return files
        return f.gh(endpoint.replace('repos/'+repo, 'repos/o/n'))
    with pytest.raises(eph.Refused, match='classifier'):
        auto.arm(repo, 7, HEAD, gh=gh, run=f.run, review_mode='none',
                 verdict={'approved': True}, dry_run=True)
    assert not f.calls


def _classifier_pr(repo):
    f = Forge(); f.info.update(changed_files=1)
    f.info['base']['sha'] = 'b'*40
    files = [{'filename': 'ci/change-classes.yml', 'status': 'modified'}]

    def gh(endpoint):
        if '/files?' in endpoint: return files
        return f.gh(endpoint.replace('repos/'+repo, 'repos/o/n'))
    return f, gh


def test_alias_mapping_the_protected_repo_elsewhere_cannot_unprotect_it(monkeypatch):
    from shantytown import config, operator_policy
    monkeypatch.setattr(operator_policy, '_load', lambda root=None: (config.OperatorPolicy(
        repository_aliases=(('intigraph/quipu', 'other/repo'),)), None))
    f, gh = _classifier_pr('intigraph/quipu')
    with pytest.raises(eph.Refused, match='classifier'):
        auto.arm('intigraph/quipu', 7, HEAD, gh=gh, run=f.run, review_mode='none',
                 verdict={'approved': True}, dry_run=True)
    assert not f.calls


def _broken_operator(monkeypatch, tmp_path):
    from shantytown import operator_policy
    (tmp_path / 'shantytown.toml').write_text('[operator]\nname = "Not A Handle"\n'
                                             'repository_aliases = { "old/catalog" = "intigraph/quipu" }\n')
    error = operator_policy._read(tmp_path / 'shantytown.toml')[1]
    assert isinstance(error, operator_policy.Unreadable)
    monkeypatch.setattr(operator_policy, '_load', lambda root=None: (None, error))


@pytest.mark.parametrize('repo,match', [('intigraph/quipu', 'classifier'),
                                        ('legacy-owner/quipu', 'operator policy UNKNOWN'),
                                        ('old/catalog', 'operator policy UNKNOWN')])
def test_unreadable_operator_policy_refuses_auto_arm_with_zero_effects(repo, match, monkeypatch, tmp_path):
    # The protected slug keeps its gate without reading the policy; a slug that
    # might be its unknown alias refuses on the named error.
    _broken_operator(monkeypatch, tmp_path)
    f, gh = _classifier_pr(repo)
    with pytest.raises(eph.Refused, match=match):
        auto.arm(repo, 7, HEAD, gh=gh, run=f.run, review_mode='none',
                 verdict={'approved': True}, dry_run=False)
    assert not f.calls


def test_unreadable_operator_policy_does_not_refuse_unrelated_repos(monkeypatch, tmp_path):
    # Red before the repo test moved ahead of the policy read: a broken
    # [operator] refused auto-arm on every repository.
    _broken_operator(monkeypatch, tmp_path)

    def gh(endpoint):
        raise AssertionError(f'an unrelated repo reads no classifier inputs: {endpoint}')
    assert auto.quipu_ci_authority('o/n', 7, HEAD, Forge().info, gh) is None


@pytest.mark.parametrize('base', [{}, {'repo': {'full_name': 'intigraph/quipu'}}])
def test_unreadable_alias_policy_requires_proof_of_unrelated_base(monkeypatch, tmp_path, base):
    _broken_operator(monkeypatch, tmp_path)
    with pytest.raises(eph.Refused, match='operator policy UNKNOWN'):
        auto.quipu_ci_authority('old/catalog', 7, HEAD, {'base': base}, None)


def test_absent_config_keeps_neutral_defaults_for_auto_arm(monkeypatch, tmp_path):
    from shantytown import operator_policy
    monkeypatch.undo()
    operator_policy._CACHE.clear()
    assert operator_policy.checked(tmp_path).repository_aliases == ()


@pytest.mark.parametrize('fault', ['none', 'missing-count', 'bool-count', 'large', 'partial',
                                 'duplicate', 'malformed', 'missing-rename', 'head', 'base', 'branch', 'node'])
def test_quipu_classifier_coverage_is_complete_and_bound_before_any_arm(fault):
    import copy
    f = Forge(); f.info.update(changed_files=1); f.info['base']['sha'] = 'b'*40
    files = [{'filename': 'src/lib.rs', 'status': 'modified'}]
    if fault == 'missing-count': f.info.pop('changed_files')
    elif fault == 'bool-count': f.info['changed_files'] = True
    elif fault == 'large': f.info['changed_files'] = 101
    elif fault == 'partial': files = []
    elif fault == 'duplicate': files *= 2; f.info['changed_files'] = 2
    elif fault == 'malformed': files = [{}]
    elif fault == 'missing-rename': files[0]['status'] = 'renamed'
    reads = []
    def gh(endpoint):
        reads.append(endpoint)
        if '/files?' in endpoint: return files
        value = copy.deepcopy(f.gh(endpoint.replace('repos/intigraph/quipu', 'repos/o/n')))
        if endpoint.endswith('/pulls/7') and len([r for r in reads if r.endswith('/pulls/7')]) > 1:
            if fault == 'head': value['head']['sha'] = 'c'*40
            elif fault == 'base': value['base']['sha'] = 'c'*40
            elif fault == 'branch': value['base']['ref'] = 'other'
            elif fault == 'node': value['node_id'] = 'PR_OTHER'
        return value
    if fault == 'none':
        assert auto.arm('intigraph/quipu', 7, HEAD, gh=gh, run=f.run,
                        review_mode='none', dry_run=True)[0] == 'approved-waiting'
    else:
        with pytest.raises(eph.Refused):
            auto.arm('intigraph/quipu', 7, HEAD, gh=gh, run=f.run,
                     review_mode='none', dry_run=True)
    assert not f.calls


def test_merge_event_cannot_construct_another_merge_agent():
    with pytest.raises(ValueError, match='never spawned'):
        pe.argv(dict(job='merge'))


def test_cli_shared_path_reads_none_policy_before_arming(monkeypatch, tmp_path):
    f = Forge()
    monkeypatch.setattr(cli, '_spawn_verdict_approval', lambda *a, **k: None)
    f.info['node_id'] = 'PR_1'
    assert cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False), 'o/n', 7, HEAD,
                                gh=f.gh, run=f.run,
                                review_reader=lambda *a, **k: [{'mode': 'none'}])[0] == 'auto-merge'


def test_satisfied_event_arms_before_round_cap_without_spawning(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, panes, launched = store
    monkeypatch.setattr(cli, '_gh_json', no_open_prs)
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"),
                 repo="o/n", pr=7, head=HEAD, job="auto-merge", item="it-1",
                 reason="review-satisfied")
    path = tmp_path / "events.jsonl"; path.write_text(json.dumps(event) + "\n")
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(pe, "review_rounds", lambda r: {("o/n", 7): {"1", "2", "3"}})
    calls = []
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a: calls.append(a) or ("auto-merge", "armed"))
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(calls) == 1 and launched == [] and not eph.tickets(root)
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(calls) == 1


def test_none_mode_review_event_arms_without_review_job(store, tmp_path, monkeypatch):
    monkeypatch.setattr(auto, 'disarm', lambda *a, **k: pytest.fail('none mode must not disarm'))
    from test_ephemeral import _st
    root, panes, launched = store
    monkeypatch.setattr(cli, '_gh_json', no_open_prs)
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "review"),
                 repo="o/n", pr=7, head=HEAD, job="review", item="it-1",
                 reason="new-head-unreviewed")
    path = tmp_path / "events.jsonl"; path.write_text(json.dumps(event) + "\n")
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **k: "none")
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a: ("auto-merge", "armed"))
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert not launched and not eph.records(root)


@pytest.mark.parametrize("ci", ["pending", "failure"])
def test_optional_ci_without_queue_never_merges_at_approval(ci):
    f = Forge(); f.protection["required_status_checks"] = None
    f.info["ci_state"] = ci
    with pytest.raises(eph.Refused, match="no required checks"):
        f.arm(verdict={"approved": True})
    assert not f.calls


def test_admin_bypass_without_queue_is_refused():
    f = Forge(); f.protection["enforce_admins"]["enabled"] = False
    with pytest.raises(eph.Refused, match="enforced for admins"):
        f.arm(verdict={"approved": True})
    assert not f.calls


def test_queue_owns_admission_even_without_legacy_admin_enforcement():
    f = Forge(); f.rules = [{"type": "merge_queue"}]
    f.protection = {}; f.after = "queue"
    assert f.arm(verdict={"approved": True})[0] == "enqueued"
    assert "--admin" not in f.calls[0]


def test_disabled_auto_merge_reports_actionable_blocker():
    f = Forge(); f.settings["allow_auto_merge"] = False
    with pytest.raises(eph.Refused, match="repository owner must enable"):
        f.arm(verdict={"approved": True})
    assert not f.calls


def test_unknown_policy_never_calls_merge():
    f = Forge(); original = f.gh
    def gh(path):
        if path.endswith('/protection'): raise RuntimeError('404')
        return original(path)
    f.gh = gh
    with pytest.raises(eph.Refused, match="policy is unproved"):
        f.arm(verdict={"approved": True})
    assert not f.calls


@pytest.mark.parametrize('phase', ['before', 'after'])
@pytest.mark.parametrize('fault', ['repo', 'node', 'number', 'branch', 'head', 'errors',
    'queue-without-entry', 'entry-without-queue', 'empty-entry', 'boolean', 'merged-sha', 'closed',
    'auto-date', 'auto-partial'])
def test_readback_requires_exact_identity_and_consistent_queue_or_merge(phase, fault):
    f = Forge(); f.after = 'queue'
    original = f.run
    def run(argv, **kwargs):
        result = original(argv, **kwargs)
        if argv[1:3] != ['api', 'graphql'] or phase == 'after' and not f.calls:
            return result
        answer = json.loads(result.stdout)
        repository = answer['data']['repository']; node = repository['pullRequest']
        if fault == 'repo': repository['nameWithOwner'] = 'other/project'
        elif fault == 'node': node['id'] = 'PR_other'
        elif fault == 'number': node['number'] = 8
        elif fault == 'branch': node['baseRefName'] = 'other'
        elif fault == 'head': node['headRefOid'] = 'b'*40
        elif fault == 'errors': answer['errors'] = [{'message': 'partial result'}]
        elif fault == 'queue-without-entry': node.update(isInMergeQueue=True, mergeQueueEntry=None)
        elif fault == 'entry-without-queue': node.update(isInMergeQueue=False, mergeQueueEntry={'id': 'MQ_other'})
        elif fault == 'empty-entry': node.update(isInMergeQueue=True, mergeQueueEntry={'id': ''})
        elif fault == 'boolean': node['merged'] = 'false'
        elif fault == 'merged-sha': node.update(state='MERGED', merged=True, isInMergeQueue=False,
                                               mergeQueueEntry=None, mergeCommit={'oid': 'invalid'})
        elif fault == 'closed': node['state'] = 'CLOSED'
        elif fault in ('auto-date', 'auto-partial'):
            node.update(isInMergeQueue=False, mergeQueueEntry=None,
                        autoMergeRequest={'enabledAt': True} if fault == 'auto-date' else {})
        return CompletedProcess(argv, 0, json.dumps(answer), '')
    for _ in range(2):
        with pytest.raises(eph.Refused):
            auto.arm('o/n', 7, HEAD, gh=f.gh, run=run, verdict={'approved': True})
    assert len(f.calls) == (0 if phase == 'before' else 1)


def test_queue_readback_retains_actual_entry_identity():
    f = Forge(); f.after = 'queue'
    state, receipt = f.arm(verdict={'approved': True})
    assert state == 'enqueued' and 'entry MQ_1' in receipt
    assert len(f.calls) == 1


def test_redispatch_after_lost_reply_keeps_identical_head_pin():
    f = Forge(); f.after = 'lost'
    with pytest.raises(TimeoutError):
        f.arm(verdict={'approved': True})
    f.after = 'auto'
    assert f.arm(verdict={'approved': True})[0] == 'auto-merge'
    assert len(f.calls) == 2
    assert all(call[call.index('--match-head-commit') + 1] == HEAD for call in f.calls)


@pytest.mark.parametrize('after,message,state', [
    ('auto', 'already enabled', 'auto-merge'),
    ('queue', 'already queued', 'enqueued'),
    ('merged', 'already merged', 'merged'),
])
def test_second_call_already_admitted_reconciles_exact_readback(after, message, state):
    f = Forge(); f.after = 'lost'
    with pytest.raises(TimeoutError):
        f.arm(verdict={'approved': True})
    native = f.run
    def duplicate(argv, **kw):
        if argv[1:3] == ['pr', 'merge']:
            native(argv, **kw)  # forge state becomes visible during this request
            return CompletedProcess(argv, 1, '', message)
        return native(argv, **kw)
    f.after = after; f.run = duplicate
    result, receipt = f.arm(verdict={'approved': True})
    assert result == state and 'reconciled' in receipt
    assert len(f.calls) == 2
    assert all(call[call.index('--match-head-commit') + 1] == HEAD for call in f.calls)
    if state == 'enqueued': assert 'MQ_1' in receipt
    if state == 'merged': assert ('b' * 40) in receipt


def test_closed_unmerged_readback_has_explicit_reason():
    f = Forge(); f.node['state'] = 'CLOSED'
    with pytest.raises(eph.Refused, match='PR is closed'):
        f.arm(verdict={'approved': True})
    assert not f.calls


@pytest.mark.parametrize('after', ['unarmed', 'moved'])
def test_already_admitted_error_text_cannot_replace_exact_readback(after):
    f = Forge(); f.after = after
    native = f.run
    def duplicate(argv, **kw):
        result = native(argv, **kw)
        if argv[1:3] == ['pr', 'merge']:
            return CompletedProcess(argv, 1, '', 'already enabled')
        return result
    f.run = duplicate
    with pytest.raises(eph.Refused):
        f.arm(verdict={'approved': True})
    assert len(f.calls) == 1


@pytest.mark.parametrize('fault', ['valid', 'disabled', 'source', 'fork', 'head', 'base', 'review', 'veto'])
def test_release_lane_is_declined_before_evidence_or_native_merge(fault):
    import base64
    from copy import deepcopy
    from test_release_author import files
    f = Forge()
    f.info.update(author_association='NONE', changed_files=1,
                  user={'login': 'github-actions[bot]', 'type': 'Bot'})
    f.info['head'].update(ref='release-please--branches--main', repo={'full_name': 'o/n'})
    f.info['base'].update(sha='b'*40, repo={'full_name': 'o/n'})
    if fault == 'fork': f.info['head']['repo']['full_name'] = 'outside/n'
    metadata = files()
    if fault == 'source': metadata = files('src/main.py')
    reads = []
    original = f.gh
    def gh(path):
        reads.append(path)
        if path.endswith('/files?per_page=100'): return metadata
        if '/compare/' in path: return {'merge_base_commit': {'sha': 'c'*40}}
        if '/contents/' in path:
            side = 'head' if path.endswith(HEAD) else 'base'
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(
                metadata[0][side + '_content'].encode()).decode()}
        if path == 'repos/o/n/pulls/7' and reads.count(path) > 1 and fault in {'head', 'base'}:
            moved = deepcopy(f.info)
            moved[fault]['sha'] = 'd'*40
            return moved
        return original(path)
    if fault == 'veto': f.reviews = [{'state': 'CHANGES_REQUESTED', 'user': {'login': 'peer'}}]
    kwargs = {'gh': gh, 'run': f.run, 'review_mode': 'non-author' if fault == 'review' else 'none'}
    if fault == 'disabled': kwargs['release_bots'] = ()
    with pytest.raises(eph.Refused, match='release-automerge'):
        auto.arm('o/n', 7, HEAD, **kwargs)
    assert f.calls == []
    assert not any('/contents/' in p for p in reads)


@pytest.mark.parametrize('branch', ['release-please--branches--main',
                                   'release-please--branches--main--project',
                                   'release-plz-2026-11-29', 'release-plz-nested/package',
                                   'release-please--custom@branch', 'release-plz-'])
@pytest.mark.parametrize('author', ['crew', 'bot'])
def test_cx2_never_arms_generated_release_lane_heads(branch, author):
    f = Forge()
    f.info['head']['ref'] = branch
    if author == 'bot':
        f.info['user'] = {'login': 'github-actions[bot]', 'type': 'Bot'}
    with pytest.raises(eph.Refused, match='release-automerge'):
        f.arm(review_mode='none')
    assert f.calls == []


def test_cli_passes_configured_release_bot_policy_to_shared_arm(monkeypatch, tmp_path):
    from shantytown import config
    (tmp_path / config.CONFIG_NAME).write_text('[ephemeral]\nrelease_bots = []\n')
    f = Forge()
    monkeypatch.setattr(cli, '_spawn_verdict_approval', lambda *a, **k: None)
    seen = []
    def arm(*a, **kw):
        seen.append(kw['release_bots'])
        return 'dry-run', 'checked'
    monkeypatch.setattr(auto, 'arm', arm)
    cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=True), 'o/n', 7, HEAD,
                          gh=f.gh, review_reader=lambda *a, **k: [{'mode': 'none'}])
    assert seen == [()]
    (tmp_path / config.CONFIG_NAME).write_text('[ephemeral]\nrelease_bots = ["human"]\n')
    with pytest.raises(eph.Refused, match='configuration unproved'):
        cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=True), 'o/n', 7, HEAD,
                              gh=f.gh, review_reader=lambda *a, **k: [{'mode': 'none'}])
    assert seen == [()]


@pytest.mark.parametrize('branch', ['fix-version-parser', 'release-please', 'feature/release-plz-thing'])
def test_ordinary_branches_retain_cx2_admission(branch):
    f = Forge()
    f.info['head']['ref'] = branch
    assert f.arm(review_mode='none')[0] == 'auto-merge'
    assert len(f.calls) == 1


@pytest.mark.parametrize("fault", [None, "author", "unknown-author", "head", "external", "fork", "missing-head", "hold", "veto", "signed-veto"])
def test_attended_report_approval_does_not_depend_on_signer_trust(monkeypatch, tmp_path, fault):
    from shantytown import gate_verdict as gv
    f = Forge()
    proof = {"approved": False, "ignored": [{"why": "verifier-not-registered"}]}
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: proof)
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        SimpleNamespace(verdict_graph="urn:test:reviews"), None))
    monkeypatch.setattr(gv, "author_agent", lambda *a, **k:
                        None if fault == "unknown-author" else "author-agent")
    job = dict(job="review", repo="o/n", pr=7, name="reviewer-agent", head=HEAD)
    if fault == "author": job["name"] = "author-agent"
    if fault == "head": f.info["head"]["sha"] = "b" * 40
    if fault == "external": f.info["author_association"] = "NONE"
    if fault == "fork": f.info["head"]["repo"]["full_name"] = "outside/n"
    if fault == "missing-head": job.pop("head")
    if fault == "hold": f.info["labels"] = [{"name": "hold"}]
    if fault == "veto": f.reviews = [{"state": "CHANGES_REQUESTED", "user": {"login": "peer"}}]
    if fault == "signed-veto": proof["blocking"] = ["changes"]
    def arm():
        return cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
            "o/n", 7, HEAD, gh=f.gh, run=f.run, review_job=job, quipu=object(),
            review_reader=lambda *a, **k: [{"mode": "non-author"}])
    if fault:
        with pytest.raises(eph.Refused): arm()
        assert not f.calls
    else:
        assert arm()[0] == "auto-merge"
        assert len(f.calls) == 1


@pytest.mark.parametrize("fault,why", [
    ("unknown-author", "the PR has no recorded author agent"),
    ("author", "the reviewer is the PR's author agent"),
    ("missing-head", "the review job was launched without a pinned head"),
    ("other-head", "the reported head is not the review job's pinned head"),
    ("fork", "the PR head or base is outside the repository"),
    ("other-pr", "the report is not this PR's review job"),
])
def test_attended_refusal_names_the_missing_proof(monkeypatch, tmp_path, fault, why):
    """Two stranded approvals refused for different reasons with one message."""
    from shantytown import gate_verdict as gv
    f = Forge()
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: {"approved": False})
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        SimpleNamespace(verdict_graph="urn:test:reviews"), None))
    monkeypatch.setattr(gv, "author_agent", lambda *a, **k:
                        None if fault == "unknown-author" else "author-agent")
    job = dict(job="review", repo="o/n", pr=7, name="reviewer-agent", head=HEAD)
    if fault == "author": job["name"] = "Author-Agent"
    if fault == "missing-head": job["head"] = None
    if fault == "other-head": job["head"] = "b" * 40
    if fault == "fork": f.info["head"]["repo"]["full_name"] = "outside/n"
    if fault == "other-pr": job["pr"] = 8
    with pytest.raises(eph.Refused) as refused:
        cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
            "o/n", 7, HEAD, gh=f.gh, run=f.run, review_job=job, quipu=object(),
            review_reader=lambda *a, **k: [{"mode": "non-author"}])
    assert str(refused.value) == "non-author exact-head review job is unproved: " + why
    assert not f.calls


@pytest.mark.parametrize("failure", ["gate query incomplete", "verify failed", None])
def test_attended_report_refuses_unknown_veto_read(monkeypatch, tmp_path, failure):
    from shantytown import gate_verdict as gv
    f = Forge()
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        SimpleNamespace(verdict_graph="urn:test:reviews" if failure else ""), None))
    def unreadable(*a, **kw):
        raise gv.VerdictError(failure)
    monkeypatch.setattr(gv, "approval", unreadable)
    monkeypatch.setattr(gv, "trusted_signers", lambda: {})
    monkeypatch.setattr(gv, "author_agent", lambda *a, **k: "author-agent")
    job = dict(job="review", repo="o/n", pr=7, name="reviewer-agent", head=HEAD)
    with pytest.raises(eph.Refused, match="UNKNOWN.*veto"):
        cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
            "o/n", 7, HEAD, gh=f.gh, run=f.run, review_job=job, quipu=object(),
            review_reader=lambda *a, **k: [{"mode": "non-author"}])
    assert not f.calls


@pytest.mark.parametrize("note,problem", [("signed record", "verifier-not-registered"),
                                         ("", "verdict graph unavailable")])
def test_report_attempts_auto_merge_even_when_signed_record_is_unproved(store, monkeypatch, note, problem):
    from test_ephemeral import _attended_review, _st
    root, job = _attended_review(store, monkeypatch)
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a: ("https://example.test/review", "posted"))
    monkeypatch.setattr(cli, "_spawn_write_verdict", lambda *a: (note, problem))
    calls = []
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k:
                        calls.append((a, k)) or ("auto-merge", "armed"))
    assert _st(root, "--report", "--verdict", "approve", "--head", HEAD,
               "--summary", "reviewed") == cli.CANNOT_TELL
    assert calls[0][1]["review_job"]["name"] == job["name"]
    summary = eph.read(root, job["name"])["result"]["summary"]
    assert "armed" in summary and problem in summary


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_review_only_host_approves_and_says_landing_is_elsewhere(store, monkeypatch, capsys, forge):
    """A declared review-only host: the APPROVE stands, nothing is armed or
    written, and both the result and the PR comment say where landing is."""
    from shantytown import config, gate_verdict as gv
    from test_ephemeral import _attended_review, _st
    root, job = _attended_review(store, monkeypatch)
    if forge == FORGEJO:
        eph.write(root, dict(eph.read(root, job["name"]), forge="forgejo"))
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        config.Ephemeral(review_only=True), None))
    bodies = []
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda rec, verdict, head, body:
                        bodies.append(body)
                        or ("https://example.test/review", "posted"))
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k: pytest.fail("armed"))
    monkeypatch.setattr("shantytown.forge_lifecycle.land", lambda *a, **k: pytest.fail("landed"))
    monkeypatch.setattr(gv, "write", lambda *a, **k: pytest.fail("verdict written"))
    capsys.readouterr()
    # The fixture's item/evidence stubs end CANNOT_TELL on their own; what
    # matters is that no landing or verdict problem is added to them.
    assert _st(root, "--report", "--verdict", "approve", "--head", HEAD,
               "--summary", "reviewed") in (cli.OK, cli.CANNOT_TELL)
    err = capsys.readouterr().err
    assert "auto-merge" not in err and "verdict" not in err
    rec = eph.read(root, job["name"])
    summary = rec["result"]["summary"]
    assert rec["result"]["verdict"] == "approve"
    assert cli.REVIEW_ONLY_LANDING in summary and cli.REVIEW_ONLY_LANDING in bodies[0]
    assert "unproved" not in summary and "verdict_graph is unset" not in summary
    assert rec["landing"]["state"] == "elsewhere"
    # Somebody must still land it: the result reaches a lead.
    assert eph.lifecycle_route(rec) == eph.TO_LEAD


def test_unset_verdict_graph_without_the_declaration_still_reports_as_today(store, monkeypatch, capsys):
    """The control: the same host without review_only keeps today's warnings."""
    from shantytown import config
    from test_ephemeral import _attended_review, _st
    root, job = _attended_review(store, monkeypatch)
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (config.Ephemeral(), None))
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a: ("https://example.test/review", "posted"))
    def refused(*a, **k):
        raise eph.Refused("UNKNOWN signed veto state; auto-merge not armed")
    monkeypatch.setattr(cli, "_spawn_auto_merge", refused)
    assert _st(root, "--report", "--verdict", "approve", "--head", HEAD,
               "--summary", "reviewed") == cli.CANNOT_TELL
    assert "auto-merge unproved (Refused)" in capsys.readouterr().err
    rec = eph.read(root, job["name"])
    summary = rec["result"]["summary"]
    assert rec["result"]["verdict"] == "approve"
    assert "verdict record not written: [ephemeral] verdict_graph is unset" in summary
    assert "auto-merge unproved (Refused)" in summary
    assert cli.REVIEW_ONLY_LANDING not in summary and rec["landing"]["state"] == "unproved"


def test_review_only_config_parses_and_excludes_a_verdict_graph(tmp_path):
    from shantytown import config
    path = tmp_path / "shantytown.toml"
    ok = config._ephemeral(path, {"review_only": True})
    assert ok.review_only and not ok.verdict_graph
    assert not config._ephemeral(path, {}).review_only
    with pytest.raises(config.ConfigError, match="excludes"):
        config._ephemeral(path, {"review_only": True, "verdict_graph": "urn:g"})
    with pytest.raises(config.ConfigError, match="true or false"):
        config._ephemeral(path, {"review_only": "yes"})


@pytest.mark.parametrize("trust", ["unsigned", "unpinned", "unregistered"])
@pytest.mark.parametrize("scope", ["current-peer", "old-head", "author"])
def test_attended_approval_respects_untrusted_current_head_veto(monkeypatch, tmp_path, trust, scope):
    from test_gate_verdict import FakeQuipu, GRAPH, SEED, SIGNER, _record
    from shantytown import gate_verdict as gv

    f = Forge()
    q = FakeQuipu()
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        SimpleNamespace(verdict_graph=GRAPH), None))
    monkeypatch.setattr(gv, "trusted_signers", lambda: (
        {} if trust == "unpinned" else {SIGNER: gv.public_key(SEED).hex()}))
    gv.write_authorship(quipu=q, graph=GRAPH, node_id="PR_1", agent="lex")
    job = dict(job="review", repo="o/n", pr=7, name="approving-reviewer", head=HEAD)

    def arm():
        return cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
            "o/n", 7, HEAD, gh=f.gh, run=f.run, review_job=job, quipu=q,
            review_reader=lambda *a, **k: [{"mode": "non-author"}])

    # Prove the fixture can arm before adding the other reviewer's veto.
    assert arm()[0] == "auto-merge"
    f.calls.clear()
    f.node["autoMergeRequest"] = None
    veto = _record(pr=7, pr_node="PR_1", outcome="changes",
                   by="lex" if scope == "author" else "blocking-reviewer",
                   author_agent=None if scope == "author" else "lex",
                   head="b" * 40 if scope == "old-head" else HEAD)
    if trust == "unsigned":
        q.knot(veto.turtle(), GRAPH)
    else:
        gv.write(veto, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    if scope == "current-peer":
        with pytest.raises(eph.Refused, match="requests changes"):
            arm()
        assert not f.calls
    elif scope == "old-head":
        # Review ruling B: a REQUEST CHANGES on an older head still
        # stands until a later APPROVE at the current head clears it.
        with pytest.raises(eph.Refused, match="outstanding REQUEST CHANGES .* at head bbbbbbbbbbbb"):
            arm()
        assert not f.calls
    else:
        assert arm()[0] == "auto-merge"
        assert len(f.calls) == 1


# aegis-fmz8 (rule aegis-imr): workflow definitions are never auto-merged.
@pytest.mark.parametrize('path', ['.github/workflows/ci.yml', '.forgejo/workflows/test.yaml',
                                  '.gitea/workflows/x.yml', 'action.yml', 'tools/setup/action.yaml',
                                  'sub/.github/workflows/release.yml', '.GitHub/Workflows/CI.yml'])
def test_workflow_definition_pr_is_refused_and_never_armed(path):
    f = Forge(); f.changed = [{'filename': 'src/lib.rs', 'status': 'modified'},
                              {'filename': path, 'status': 'modified'}]
    f.info['changed_files'] = 2
    with pytest.raises(eph.Refused, match='never auto-merged'):
        f.arm(verdict={'approved': True})
    assert f.calls == []


def test_renaming_a_workflow_away_is_still_a_workflow_change():
    f = Forge(); f.changed = [{'filename': 'docs/old-ci.yml', 'status': 'renamed',
                               'previous_filename': '.github/workflows/ci.yml'}]
    with pytest.raises(eph.Refused, match='never auto-merged'):
        f.arm(verdict={'approved': True})
    assert f.calls == []


@pytest.mark.parametrize('path', ['docs/workflows.md', 'src/github/workflows.rs', 'action.yml.bak',
                                  'actions/build.yml'])
def test_ordinary_files_named_like_workflows_still_arm(path):
    assert not auto.is_workflow_definition(path)
    f = Forge(); f.changed = [{'filename': path, 'status': 'modified'}]
    assert f.arm(verdict={'approved': True})[0] == 'auto-merge'


@pytest.mark.parametrize('fault', ['missing-count', 'short-list', 'malformed', 'base-moved'])
def test_unproved_file_coverage_refuses_rather_than_arming(fault):
    f = Forge()
    if fault == 'missing-count': f.info.pop('changed_files')
    elif fault == 'short-list': f.info['changed_files'] = 2
    elif fault == 'malformed': f.changed = [{}]
    gh = f.gh
    if fault == 'base-moved':
        reads = []
        def gh(path):
            out = f.gh(path)
            if path == 'repos/o/n/pulls/7':
                reads.append(1)
                if len(reads) > 1:
                    return dict(out, base={'ref': 'main', 'sha': 'd'*40})
            return out
    with pytest.raises(eph.Refused, match='workflow-definition guard'):
        auto.arm('o/n', 7, HEAD, gh=gh, run=f.run, verdict={'approved': True})
    assert f.calls == []


def test_more_than_one_page_of_files_is_read_completely():
    f = Forge(); f.changed = [{'filename': f'src/f{i}.rs', 'status': 'added'} for i in range(150)]
    f.changed.append({'filename': '.github/workflows/late.yml', 'status': 'added'})
    f.info['changed_files'] = len(f.changed)
    with pytest.raises(eph.Refused, match='late.yml'):
        f.arm(verdict={'approved': True})


def test_drain_records_a_workflow_refusal_and_never_arms(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, panes, launched = store
    monkeypatch.setattr(cli, '_gh_json', no_open_prs)
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"),
                 repo="o/n", pr=7, head=HEAD, job="auto-merge", item="it-1",
                 reason="review-satisfied")
    path = tmp_path / "events.jsonl"; path.write_text(json.dumps(event) + "\n")
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    def refuse(*a, **k):
        raise eph.Refused("workflow definition changes are never auto-merged (aegis-imr); "
                          "land by hand at complete green: .github/workflows/ci.yml")
    monkeypatch.setattr(cli, "_spawn_auto_merge", refuse)
    _st(root, "--drain-events", str(path))
    _st(root, "--drain-events", str(path))
    ledger = pe._ledger(root)
    refused = [r for r in ledger if r["event_id"] == event["event_id"] and r["outcome"] == "refused"]
    assert len(refused) == 1 and "never auto-merged" in refused[0]["detail"]
    assert not [r for r in ledger if r["outcome"] == "admitted"]
    assert launched == []


@pytest.mark.parametrize("labels", [None, {}, "hold", [None], [{}], [{"name": None}], [{"name": ""}]])
@pytest.mark.parametrize("after", ["auto", "queue"])
def test_unreadable_labels_never_arm_or_enqueue(labels, after):
    f = Forge(); f.after = after
    f.info["labels"] = labels
    with pytest.raises(eph.Refused, match="labels.*unproved"):
        f.arm(review_mode="none")
    assert not f.calls


def test_missing_labels_never_arm():
    f = Forge(); f.info.pop("labels")
    with pytest.raises(eph.Refused, match="labels.*unproved"):
        f.arm(review_mode="none")
    assert not f.calls


@pytest.mark.parametrize("after", ["auto", "queue"])
def test_hold_removal_allows_pinned_admission_without_review(after):
    f = Forge(); f.after = after
    f.info["labels"] = [{"name": "hold"}]
    with pytest.raises(eph.Refused, match="merge hold"):
        f.arm(review_mode="none")
    assert not f.calls
    f.info["labels"] = []
    assert f.arm(review_mode="none")[0] == ("enqueued" if after == "queue" else "auto-merge")
    assert f.calls[0][f.calls[0].index("--match-head-commit") + 1] == HEAD


@pytest.mark.parametrize("job,reason", [("auto-merge", "review-satisfied"),
                                        ("merge", "green-and-approved"),
                                        ("review", "new-head-unreviewed")])
@pytest.mark.parametrize("labels", [[{"name": "hold"}], None])
def test_drain_keeps_hold_pending_then_retries_after_removal(
        store, tmp_path, monkeypatch, job, reason, labels):
    from test_ephemeral import _st
    root, panes, launched = store
    f = Forge(); f.info["labels"] = labels
    monkeypatch.setattr(cli, "_gh_json", no_open_prs)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **k: "none")
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a: f.arm(review_mode="none"))
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, job), repo="o/n", pr=7,
                 head=HEAD, job=job, item="it-1", reason=reason)
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(event) + "\n")
    assert _st(root, "--drain-events", str(path)) == cli.CANNOT_TELL
    assert not f.calls and not launched and not eph.tickets(root)
    assert event["event_id"] not in pe.settled(root)
    f.info["labels"] = []
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(f.calls) == 1
    assert pe.settled(root)[event["event_id"]]["outcome"] == "admitted"


@pytest.mark.parametrize("label", ["hold", "HOLD", "do-not-merge"])
def test_hold_disarms_existing_auto_merge_before_other_admission_checks(label):
    f = Forge()
    f.info["labels"] = [{"name": label}]
    f.node["autoMergeRequest"] = {"enabledAt": "earlier"}
    f.info["changed_files"] = None
    calls = []
    def run(argv, **kwargs):
        if "--disable-auto" in argv:
            calls.append(argv)
            f.node["autoMergeRequest"] = None
            return CompletedProcess(argv, 0, "", "")
        return f.run(argv, **kwargs)
    with pytest.raises(eph.Refused, match="merge hold"):
        auto.arm("o/n", 7, HEAD, gh=f.gh, run=run, review_mode="none")
    assert len(calls) == 1
    assert f.node["autoMergeRequest"] is None
    assert not f.calls


@pytest.mark.parametrize("state", ["auto-merge", "enqueued"])
@pytest.mark.parametrize("failure", [None, "unchanged", "moved", "dry-run"])
def test_hold_disarm_requires_unarmed_exact_head_readback(state, failure):
    f = Forge(); f.info["labels"] = [{"name": "hold"}]
    f.node["autoMergeRequest"] = {"enabledAt": "earlier"}
    if state == "enqueued":
        f.node.update(isInMergeQueue=True, mergeQueueEntry={"id": "MQ_1"})
    mutations = []
    def run(argv, **kwargs):
        if "--disable-auto" in argv or any("dequeuePullRequest(input:" in a for a in argv):
            mutations.append(argv)
            if failure != "unchanged":
                f.node.update(isInMergeQueue=False, mergeQueueEntry=None)
                if "--disable-auto" in argv:
                    f.node["autoMergeRequest"] = None
            if failure == "moved":
                f.node["headRefOid"] = "b" * 40
            return CompletedProcess(argv, 0, '{"data":{"dequeuePullRequest":{"clientMutationId":null}}}', '')
        return f.run(argv, **kwargs)
    match = {None: "merge hold", "unchanged": "disarm is unproved",
             "moved": "head moved", "dry-run": "would disarm"}[failure]
    with pytest.raises(eph.Refused, match=match):
        auto.arm("o/n", 7, HEAD, gh=f.gh, run=run, review_mode="none",
                 dry_run=failure == "dry-run")
    assert not f.calls
    assert bool(mutations) == (failure != "dry-run")
    if failure is None:
        assert not f.node["autoMergeRequest"] and not f.node["isInMergeQueue"]


def test_drain_disarms_held_pr_on_two_cycles(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, panes, launched = store
    f = Forge(); f.info["labels"] = [{"name": "hold"}]
    f.node["autoMergeRequest"] = {"enabledAt": "earlier"}
    disarmed = []
    def run(argv, **kwargs):
        if "--disable-auto" in argv:
            disarmed.append(argv)
            f.node["autoMergeRequest"] = None
            return CompletedProcess(argv, 0, "", "")
        return f.run(argv, **kwargs)
    monkeypatch.setattr(cli, "_gh_json", no_open_prs)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a: auto.arm(
        "o/n", 7, HEAD, gh=f.gh, run=run, review_mode="none"))
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
                 head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"; path.write_text(json.dumps(event) + "\n")
    for _ in range(2):
        assert _st(root, "--drain-events", str(path)) == cli.CANNOT_TELL
        assert f.node["autoMergeRequest"] is None
        assert event["event_id"] not in pe.settled(root)
    assert len(disarmed) == 1
    assert not f.calls and not launched


@pytest.mark.parametrize('case', ['event', 'label', 'p0', 'ordinary', 'occupied', 'hold', 'late-hold', 'fallback-hold',
                                  'refused', 'committed-error', 'pending', 'red', 'unknown'])
def test_lifecycle_queue_jump(store, tmp_path, monkeypatch, case):
    f = Forge()
    if case not in {'ordinary', 'p0'}:
        f.info['labels'] = [{'name': 'critical-path'}]
    if case == 'hold':
        f.info['labels'].append({'name': 'hold'})
    f.rules = [{'type': 'merge_queue'}]
    gh, run = f.gh, f.run
    mutations = []
    reads = []

    def forge(path):
        if path.endswith('/check-runs?per_page=100'):
            return {'check_runs': [{'name': 'test', 'status': 'completed',
                                    'conclusion': 'success' if case != 'red' else 'failure'}]}
        if path.endswith('/status'):
            return {'state': 'pending' if case == 'pending' else 'success'}
        return gh(path)

    def perform(argv, **kw):
        query = next((x for x in argv if x.startswith('query=')), '')
        if 'pullRequests(first:100' in query:
            if case == 'late-hold':
                f.info['labels'] = [{'name': 'hold'}]
            entry = {'jump': True} if case == 'occupied' else None
            return CompletedProcess(argv, 0, json.dumps({'data': {'repository': {
                'nameWithOwner': 'o/n', 'mergeQueue': {'id': 'Q'},
                'pullRequests': {'nodes': [{'mergeQueueEntry': entry}],
                                'pageInfo': {'hasNextPage': False}}}}}), '')
        if 'enqueuePullRequest(input:' in query:
            mutations.append(argv)
            if case == 'unknown':
                return CompletedProcess(argv, 0, '{}', '')
            if case == 'fallback-hold':
                f.info['labels'] = [{'name': 'hold'}]
                return CompletedProcess(argv, 1, '{"errors":[{}]}', '')
            if case != 'refused':
                f.node.update(isInMergeQueue=True, mergeQueueEntry={
                    'id': 'MQ_1', 'jump': True, 'position': 1, 'state': 'QUEUED'})
            if case in {'refused', 'committed-error'}:
                return CompletedProcess(argv, 1, '{"errors":[{"message":"refused"}]}', '')
            return CompletedProcess(argv, 0, '{"data":{"enqueuePullRequest":{"mergeQueueEntry":{"jump":true}}}}', '')
        if argv[1:3] == ['pr', 'merge'] and mutations:
            assert reads[-1] == 'unarmed'  # reconcile before fallback
        result = run(argv, **kw)
        if 'pullRequest(number:' in query:
            reads.append('enqueued' if f.node['isInMergeQueue'] else 'unarmed')
        return result

    monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a, **k: 'none')
    monkeypatch.setattr(cli, '_spawn_verdict_approval', lambda *a, **k: {})
    if case == 'p0':
        f.info['head']['ref'] = 'wt/eph-task-123abc'
        eph.write(tmp_path, dict(name='eph-task-123abc', job='task', repo='o/n', pr=7, item='work-1',
                                 state=eph.DONE, result=dict(verdict='done', at=2.0)))
        monkeypatch.setattr(eph, 'read', lambda *a: {'repo': 'o/n', 'pr': 7, 'item': 'work-1'})
        monkeypatch.setattr(cli, '_tracker', lambda a: object())
        from shantytown import work_item
        monkeypatch.setattr(work_item, 'exact', lambda *a: SimpleNamespace(priority=0))
    if case in {'hold', 'unknown', 'late-hold', 'fallback-hold'}:
        with pytest.raises(eph.Refused):
            cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
                                 'o/n', 7, HEAD, gh=forge, run=perform)
        assert f.calls == []
        assert len(mutations) == int(case in {'unknown', 'fallback-hold'})
        return
    if case == 'event':
        from test_ephemeral import _st
        root, _, launched = store
        original = cli._spawn_auto_merge
        receipts = []
        def arm_event(a, repo, pr, head):
            result = original(a, repo, pr, head, gh=forge, run=perform)
            receipts.append(result)
            return result
        monkeypatch.setattr(cli, '_spawn_auto_merge', arm_event)
        monkeypatch.setattr(cli, '_gh_json', no_open_prs)
        monkeypatch.setattr(cli, '_drain_event_pr_stale', lambda e, **kw: '')
        event = dict(event_id=pe.event_id('o/n', 7, HEAD, 'auto-merge'),
                     repo='o/n', pr=7, head=HEAD, job='auto-merge',
                     item='it-1', reason='review-satisfied')
        path = tmp_path / 'events.jsonl'
        path.write_text(json.dumps(event) + '\n')
        assert _st(root, '--drain-events', str(path)) == cli.OK
        assert not launched and pe.settled(root)[event['event_id']]['outcome'] == 'admitted'
        state, receipt = receipts[0]
    else:
        state, receipt = cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
                                              'o/n', 7, HEAD, gh=forge, run=perform)
    if case in {'event', 'label', 'p0', 'committed-error'}:
        assert state == 'enqueued' and 'enqueued at front (jump)' in receipt
        assert len(mutations) == 1 and f.calls == []
    else:
        assert state == 'auto-merge' and len(f.calls) == 1
        assert len(mutations) == (1 if case == 'refused' else 0)
    if case in {'refused', 'committed-error'}:
        assert 'jump refused; normal enqueue' in receipt
@pytest.mark.parametrize("present", [False, True])
def test_cli_requires_rest_arm_receipt(monkeypatch, tmp_path, present):
    f = Forge()
    f.info["auto_merge"] = {"enabled_by": {"login": "bot"}} if present else None
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: None)
    call = lambda: cli._spawn_auto_merge(
        SimpleNamespace(root=tmp_path, dry_run=False), "o/n", 7, HEAD,
        gh=f.gh, run=f.run, review_reader=lambda *a, **k: [{"mode": "none"}])
    if present:
        assert call()[0] == "auto-merge"
    else:
        with pytest.raises(eph.Refused, match="arm unverified: auto_merge absent at " + HEAD):
            call()
    assert len(f.calls) == 1


@pytest.mark.parametrize("case", ["dropped", "held", "queued", "moved", "inconsistent", "offline"])
def test_settled_event_rearms_dropped_arm_once(store, tmp_path, monkeypatch, case):
    from test_ephemeral import _st
    root, panes, launched = store
    f = Forge()
    f.info.update(auto_merge=None, mergeable_state="clean")
    if case == "held":
        f.info["labels"] = [{"name": "hold"}]
    elif case == "queued":
        f.node.update(isInMergeQueue=True, mergeQueueEntry={"id": "MQ_1"})
    elif case == "moved":
        f.node["headRefOid"] = "b" * 40
    elif case == "inconsistent":
        f.node["isInMergeQueue"] = True

    def run(argv, **kwargs):
        if case == "offline":
            raise TimeoutError("forge unavailable")
        return f.run(argv, **kwargs)

    monkeypatch.setattr(auto.subprocess, "run", run)
    def gh(path):
        if "pulls?" in path:
            return []
        if path.endswith("/status"):
            return {"sha": HEAD, "state": "success", "total_count": 1}
        if "/check-runs?" in path:
            return {"total_count": 1, "check_runs": [dict(
                head_sha=HEAD, status="completed", conclusion="success")]}
        return f.gh(path)
    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a: f.arm(review_mode="none"))
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
                 head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    pe.settle(root, event, "admitted", 1, "enqueued; entry MQ_1")
    path = tmp_path / "events.jsonl"
    path.write_text((json.dumps(event) + "\n") * 2)
    before = pe._ledger(root)
    if case != "dropped":
        expected = cli.OK if case in {"held", "queued"} else cli.CANNOT_TELL
        for _ in range(2):
            assert _st(root, "--drain-events", str(path)) == expected
            assert pe._ledger(root) == before
            assert not f.calls and not launched
        if case == "queued":
            assert not auto.dropped_arm("o/n", 7, HEAD, gh=gh)
            f.node.update(isInMergeQueue=False, mergeQueueEntry=None)
    if case in {"dropped", "queued"}:
        assert _st(root, "--drain-events", str(path)) == cli.OK
        assert len(f.calls) == 1 and not launched
        f.info["auto_merge"] = {"enabled_by": {"login": "bot"}}
        assert _st(root, "--drain-events", str(path)) == cli.OK
        assert len(f.calls) == 1


@pytest.mark.parametrize("case,kind,before,command,after", [
    ("existing", "observed-existing", "merged", "not-run", "merged"),
    ("queued", "observed-existing", "enqueued", "not-run", "enqueued"),
    ("merged", "fresh", "unarmed", "zero", "merged"),
    ("auto", "fresh", "unarmed", "zero", "auto-merge"),
    ("queue", "fresh", "unarmed", "zero", "enqueued"),
    ("race", "reconciled", "unarmed", "nonzero", "merged"),
    ("moved", "unknown", "unarmed", "zero", "unknown"),
    ("unarmed", "unknown", "unarmed", "zero", "unknown"),
    ("refused", "unknown", "unarmed", "nonzero", "unknown"),
    ("lost", "unknown", "unarmed", "unknown", "unknown"),
])
def test_scheduled_execution_receipt(store, tmp_path, monkeypatch, capsys,
                                     case, kind, before, command, after):
    from test_ephemeral import _st
    root, _, launched = store
    f = Forge()
    f.after = "merged" if case == "race" else case
    if case == "existing":
        f.info["merged"] = True
        f.node.update(state="MERGED", merged=True, mergeCommit={"oid": "b"*40})
    if case == "queued":
        f.node.update(isInMergeQueue=True, mergeQueueEntry={"id": "MQ_1"})

    def run(argv, **kw):
        result = f.run(argv, **kw)
        if argv[1:3] == ["pr", "merge"]:
            f.info["merged"] = f.node["merged"]
            result.stdout = result.stderr = "secret-command-output"
            if case == "race":
                result.returncode = 1
        return result

    monkeypatch.setattr(cli, "_gh_json", no_open_prs)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: None)
    shared = cli._spawn_auto_merge
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda a, *args: shared(
        a, *args, gh=f.gh, run=run, review_reader=lambda *a, **k: [{"mode": "none"}]))
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
                 head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(event) + "\n")
    failed = kind == "unknown"
    assert _st(root, "--drain-events", str(path)) == (cli.CANNOT_TELL if failed else cli.OK)
    assert not launched and len(f.calls) == (0 if command == "not-run" else 1)
    row = pe._ledger(root)[-1]
    for key in ("event_id", "repo", "pr", "head"):
        assert row[key] == event[key]
    assert row["outcome"] == ("refused" if failed else "admitted")
    assert row["auto_merge_execution"] == dict(kind=kind, before=before, command=command, after=after)
    if after == "merged":
        assert "as merge commit " + "b"*40 in row["detail"]
    assert "secret-command-output" not in pe.ledger_path(root).read_text() + str(capsys.readouterr())


def test_drain_absent_receipt_stays_pending_and_is_reoffered(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, panes, launched = store
    f = Forge(); f.info["auto_merge"] = None
    monkeypatch.setattr(cli, "_gh_json", no_open_prs)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: None)
    shared = cli._spawn_auto_merge
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda a, *args: shared(
        a, *args, gh=f.gh, run=f.run, review_reader=lambda *a, **k: [{"mode": "none"}]))
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
                 head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"; path.write_text(json.dumps(event) + "\n")
    assert _st(root, "--drain-events", str(path)) == cli.CANNOT_TELL
    assert event["event_id"] not in pe.settled(root)
    assert "auto_merge absent" in pe._ledger(root)[-1]["detail"]
    assert pe._ledger(root)[-1]["auto_merge_execution"]["kind"] == "unknown"
    f.info.pop("auto_merge")
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert pe.settled(root)[event["event_id"]]["outcome"] == "admitted"
    assert pe._ledger(root)[-1]["auto_merge_execution"]["kind"] == "observed-existing"
    assert len(f.calls) == 1  # The later read proves the first arm; no second mutation.


@pytest.mark.parametrize("fault", ["draft", "moved", "pending", "red", "partial", "dark", "armed"])
def test_dropped_arm_requires_positive_ready_green_evidence(fault):
    f = Forge(); f.info.update(auto_merge=None, mergeable_state="clean")
    checks = {"total_count": 1, "check_runs": [dict(
        head_sha=HEAD, status="completed", conclusion="success")]}
    status = {"sha": HEAD, "state": "success", "total_count": 1}
    if fault == "draft": f.info["draft"] = True
    elif fault == "moved": f.info["head"]["sha"] = "b" * 40
    elif fault == "pending": checks["check_runs"][0]["status"] = "queued"
    elif fault == "red": status["state"] = "failure"
    elif fault == "partial": checks["total_count"] = 2
    elif fault == "dark": checks.update(total_count=0, check_runs=[]); status["total_count"] = 0
    elif fault == "armed": f.info["auto_merge"] = {"enabled_by": {"login": "bot"}}
    def gh(path):
        if path.endswith("/status"): return status
        if "/check-runs?" in path: return checks
        return f.gh(path)
    assert not auto.dropped_arm("o/n", 7, HEAD, gh=gh)
    assert not f.calls


def test_reopened_admission_retains_pending_deadline(tmp_path):
    ev = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
              head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    pe.settle(tmp_path, ev, "admitted", 1)
    pe.settle(tmp_path, ev, "arm-unverified", 2)
    assert not pe.settled(tmp_path)
    assert pe.first_refused(tmp_path)[ev["event_id"]] == 2
    pe.settle(tmp_path, ev, "expired", 2 + pe.PENDING_TTL_S)
    assert pe.settled(tmp_path)[ev["event_id"]]["outcome"] == "expired"


@pytest.mark.parametrize("state", ["QUEUED", "UNMERGEABLE"])
def test_cli_queue_receipt_without_rest_auto_merge(tmp_path, monkeypatch, state):
    f = Forge()
    f.info["auto_merge"] = None
    f.node.update(isInMergeQueue=True, mergeQueueEntry={"id": "MQ_1", "state": state})
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: None)
    def call():
        return cli._spawn_auto_merge(
            SimpleNamespace(root=tmp_path, dry_run=False), "o/n", 7, HEAD,
            gh=f.gh, run=f.run, review_reader=lambda *a, **k: [{"mode": "none"}])
    if state == "UNMERGEABLE":
        with pytest.raises(eph.Refused, match="UNMERGEABLE"):
            call()
    else:
        assert call()[0] == "enqueued"
    assert not f.calls


@pytest.mark.parametrize('queued', [False, True])
@pytest.mark.parametrize('stuck', [False, True])
def test_new_head_disarm_proves_unarmed_after_queue_and_auto_removal(queued, stuck):
    f = Forge()
    f.node['autoMergeRequest'] = {'enabledAt': 'earlier'}
    if queued:
        f.node.update(isInMergeQueue=True, mergeQueueEntry={'id': 'MQ_1'})
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if any('dequeuePullRequest(input:' in arg for arg in argv):
            if not stuck:
                f.node.update(isInMergeQueue=False, mergeQueueEntry=None)
        elif '--disable-auto' in argv:
            if not stuck:
                f.node['autoMergeRequest'] = None
        else:
            return f.run(argv, **kwargs)
        return CompletedProcess(argv, 0, '{"data":{"dequeuePullRequest":{"clientMutationId":null}}}', '')

    if stuck:
        with pytest.raises(eph.Refused, match='disarm is unproved'):
            auto.disarm('o/n', 7, HEAD, gh=f.gh, run=run, reason='new review')
    else:
        state, line = auto.disarm('o/n', 7, HEAD, gh=f.gh, run=run, reason='new review')
        assert state == 'unarmed'
        assert 'disarmed stale auto-merge on new head ' + HEAD in line
        assert f.node['autoMergeRequest'] is None and not f.node['isInMergeQueue']
        assert calls[-1][1:3] == ['api', 'graphql']
        assert any('--disable-auto' in call for call in calls)
        assert any(any('dequeuePullRequest(input:' in arg for arg in call)
                   for call in calls) == queued


@pytest.mark.parametrize('failure', [False, True])
def test_review_event_disarms_before_review_admission(store, tmp_path, monkeypatch, failure):
    from test_ephemeral import _st
    root, panes, launched = store
    monkeypatch.setattr(cli, '_gh_json', no_open_prs)
    monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a, **k: 'non-author')
    with (root / 'shantytown.toml').open('a') as config:
        config.write('[ephemeral.harness_by_job]\nreview = "claude"\n')
    calls = []
    f = Forge()
    f.node['autoMergeRequest'] = {'enabledAt': 'earlier'}
    original = auto.disarm

    def run(argv, **kwargs):
        if '--disable-auto' in argv:
            if not failure:
                f.node['autoMergeRequest'] = None
            return CompletedProcess(argv, 0, '', '')
        return f.run(argv, **kwargs)

    def disarm(*args, **kwargs):
        assert not launched
        calls.append(args)
        kwargs['gh'] = f.gh
        return original(*args, **kwargs, run=run)

    monkeypatch.setattr(auto, 'disarm', disarm)
    event = dict(event_id=pe.event_id('o/n', 7, HEAD, 'review'), repo='o/n', pr=7,
                 head=HEAD, job='review', item='it-1', reason='new-head-unreviewed')
    path = tmp_path / 'events.jsonl'; path.write_text(json.dumps(event) + '\n')
    rc = _st(root, '--drain-events', str(path))
    assert calls == [('o/n', 7, HEAD)]
    if failure:
        assert rc == cli.CANNOT_TELL
        assert not launched
        assert event['event_id'] not in pe.settled(root)
    else:
        assert rc == cli.OK
        assert launched
        assert f.node["autoMergeRequest"] is None


@pytest.mark.parametrize("fault", [None, "veto", "external", "workflow", "fork", "hold", "unknown-policy"])
def test_internal_no_review_policy_without_recorded_author(monkeypatch, tmp_path, fault):
    from shantytown import gate_verdict as gv

    f = Forge()
    f.after = "queue"
    proof = dict(approved=False, approvals=[], author_agent_unknown=True, blocking=[],
                 ignored=[{"why": "registration-not-chained-to-trust-root"}])
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **kw: proof)
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        SimpleNamespace(verdict_graph="urn:test:reviews"), None))
    monkeypatch.setattr(gv, "author_agent", lambda *a, **kw: None)
    job = dict(job="review", repo="o/n", pr=7, name="reviewer-agent", head=HEAD)
    if fault == "veto": proof["blocking"] = [{"verdict": "changes"}]
    if fault == "external": f.info["author_association"] = "NONE"
    if fault == "workflow": f.changed[0]["filename"] = ".github/workflows/test.yml"
    if fault == "fork": f.info["head"]["repo"]["full_name"] = "outside/n"
    if fault == "hold": f.info["labels"] = [{"name": "do-not-merge"}]
    rows = [] if fault == "unknown-policy" else [{"mode": "none"}]

    def arm():
        return cli._spawn_auto_merge(SimpleNamespace(root=tmp_path, dry_run=False),
            "o/n", 7, HEAD, gh=f.gh, run=f.run, review_job=job, quipu=object(),
            review_reader=lambda *a, **kw: rows)

    if fault:
        with pytest.raises(eph.Refused):
            arm()
        assert not f.calls
    else:
        assert arm()[0] == "enqueued"
        assert len(f.calls) == 1
    assert not proof["approved"]


def test_trust_root_registration_refusal_still_arms_attended_approval(monkeypatch, tmp_path):
    from test_gate_verdict import FakeQuipu, GRAPH, SEED, SIGNER, _record
    from shantytown import gate_verdict as gv

    f, q = Forge(), FakeQuipu()
    verified = []
    def unchained(payload):
        verified.append(payload)
        return {'trusted': False, 'signature_valid': True,
                'untrusted_reason': 'registration-not-chained-to-trust-root'}
    q.verify = unchained
    monkeypatch.setattr(cli, '_spawn_verdict_policy', lambda a: (
        SimpleNamespace(verdict_graph=GRAPH), None))
    monkeypatch.setattr(gv, 'trusted_signers', lambda: {SIGNER: gv.public_key(SEED).hex()})
    gv.write_authorship(quipu=q, graph=GRAPH, node_id='PR_1', agent='author-agent')
    record = _record(pr=7, pr_node='PR_1', author_agent='author-agent')
    gv.write(record, quipu=q, graph=GRAPH, seed=SEED, verifier=SIGNER)
    a = SimpleNamespace(root=tmp_path, dry_run=False)
    proof = cli._spawn_verdict_approval(a, 'o/n', 7, 'PR_1', HEAD, quipu=q)
    assert not proof['approved']
    assert 'registration-not-chained-to-trust-root' in proof['ignored'][0]['why']
    job = dict(job='review', repo='o/n', pr=7, name=record.by, head=HEAD)
    assert cli._spawn_auto_merge(a, 'o/n', 7, HEAD, gh=f.gh, run=f.run,
        review_job=job, quipu=q, review_reader=lambda *a, **k: [{'mode': 'non-author'}])[0] == 'auto-merge'
    # One verify for the gate and one for the veto re-read just before arming.
    assert len(verified) == 3 and len(f.calls) == 1
    assert f.node['autoMergeRequest'] is not None


@pytest.mark.parametrize("remaining", [1000, 999, None, True, "2000"])
def test_drain_reserve_defers_before_any_rest_work(store, tmp_path, monkeypatch, remaining):
    from test_ephemeral import _st
    from shantytown.pr_drain_budget import active
    root, _, launched = store
    ev = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
              head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(ev) + "\n")
    calls = []

    def request(endpoint):
        calls.append(endpoint)
        return {"resources": {"core": {"remaining": remaining}}}

    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", request)
    assert _st(root, "--drain-events", str(path), "--github-rest-budget", "200", "1000") == cli.CANNOT_TELL
    assert calls == ["rate_limit"]
    assert not launched and not pe.settled(root) and active.get() is None
    assert json.loads(path.read_text()) == ev


def test_reconciliation_skips_history_but_rechecks_reopened_pr(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, _, launched = store
    events = []
    for pr in range(1, 51):
        ev = dict(event_id=pe.event_id("o/n", pr, HEAD, "auto-merge"), repo="o/n", pr=pr,
                  head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
        pe.settle(root, ev, "admitted", 1, "auto-merge enabled")
        events.append(ev)
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    calls = []
    rows = []

    def request(endpoint):
        if endpoint == "rate_limit":
            return {"resources": {"core": {"remaining": 2000}}}
        calls.append(endpoint)
        if "pulls?" in endpoint:
            return rows
        assert endpoint == "repos/o/n/pulls/7"
        return {"number": 7, "state": "closed"}

    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", request)
    args = ("--drain-events", str(path), "--github-rest-budget")
    assert _st(root, *args, "1", "1000") == cli.OK
    assert len(calls) == 1
    rows.append({"number": 7})
    assert _st(root, *args, "1", "1000") == cli.CANNOT_TELL
    assert len(calls) == 2
    assert _st(root, *args, "2", "1000") == cli.OK
    assert len(calls) == 4 and not launched
    assert len(pe.settled(root)) == 50


def test_detail_reuse_is_limited_to_discovery_and_one_drain():
    from shantytown.pr_drain_budget import Discovery
    calls = []
    path = "repos/o/n/pulls/7"
    def read(endpoint):
        calls.append(endpoint)
        return {"number": 7}
    for _ in range(2):
        scan = Discovery(read)
        assert scan.read(path) == scan.read(path)
        with pytest.raises(ValueError):
            scan.candidate("o/n", 7)
    assert calls == [path, path]


def test_reserve_is_checked_again_before_event_action(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, _, launched = store
    ev = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
              head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(ev) + "\n")
    quota = iter([1100, 1000, 2000, 2000])
    calls = []

    def request(endpoint):
        if endpoint == "rate_limit":
            return {"resources": {"core": {"remaining": next(quota)}}}
        calls.append(endpoint)
        return [] if "pulls?" in endpoint else {"state": "closed", "merged": False}

    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", request)
    args = ("--drain-events", str(path), "--github-rest-budget", "200", "1000")
    assert _st(root, *args) == cli.CANNOT_TELL
    assert len(calls) == 1 and not pe.settled(root)
    assert _st(root, *args) == cli.OK
    assert len(calls) == 3 and not launched
    assert pe.settled(root)[ev["event_id"]]["outcome"] == "superseded"


def test_budget_defers_policy_without_expiring_old_refusal(store, tmp_path, monkeypatch):
    from test_ephemeral import _st

    root, _, launched = store
    ev = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
              head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(ev) + "\n")
    pe.settle(root, ev, "refused", cli.time.time() - 86410, "previous refusal")
    before = pe.ledger_path(root).read_bytes()
    f = Forge()
    calls = []
    def request(endpoint):
        if endpoint == "rate_limit":
            return {"resources": {"core": {"remaining": remaining}}}
        if "pulls?" in endpoint:
            return []
        return f.gh(endpoint)

    def arm(*args):
        nonlocal remaining
        if low:
            remaining = 1000
        auto.admission_policy("o/n", f.info, gh=cli._gh_json)
        calls.append(args)
        return "auto-merge", "armed"

    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", request)
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    args = ("--drain-events", str(path), "--github-rest-budget", "200", "1000")
    low, remaining = True, 5000
    assert _st(root, *args) == cli.CANNOT_TELL
    assert pe.ledger_path(root).read_bytes() == before and not calls
    low, remaining = False, 5000
    for _ in range(2):
        assert _st(root, *args) == cli.OK
        assert len(calls) == 1 and not launched


@pytest.mark.parametrize("count,budget,repos", [(8, 12, 1), (40, 100, 1), (40, 100, 13)])
def test_budget_rotates_past_busy_inventory_and_pending_heads(store, tmp_path, monkeypatch, count, budget, repos):
    from test_ephemeral import _st
    root, _, launched = store
    events = [dict(event_id=pe.event_id("o/n", n, HEAD, "auto-merge"), repo="o/n", pr=n,
                   head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
              for n in range(1, count + 1)]
    history = [dict(events[0], repo=f"o/r{i}", event_id=pe.event_id(f"o/r{i}", 1, HEAD, "auto-merge"))
               for i in range(1, repos)]
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in history + events))
    rows = [dict(Forge().info, number=e["pr"], mergeable_state="clean") for e in events]
    calls = []

    def request(endpoint):
        if endpoint == "rate_limit":
            return {"resources": {"core": {"remaining": 5000}}}
        if "pulls?" in endpoint:
            return rows if endpoint.startswith("repos/o/n/") else []
        if "/pulls/" in endpoint:
            if not endpoint.startswith("repos/o/n/"):
                return {"state": "closed", "merged": False}
            return rows[int(endpoint.split("/")[-1]) - 1]
        if endpoint.endswith("/status"):
            return {"state": "success"}
        assert "/check-runs?" in endpoint
        return {"check_runs": [], "total_count": 0}

    def arm(a, repo, pr, head):
        assert head == HEAD
        calls.append(pr)
        if pr != count:
            if repos > 1:
                # A costly hold can prevent every later action on this tick.
                from shantytown.pr_drain_budget import active
                while active.get().remaining:
                    cli._gh_json(f"repos/o/n/pulls/{pr}")
            raise eph.Refused("held")
        return "enqueued", "verified queue entry"

    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", request)
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    for _ in range(count + repos):
        _st(root, "--drain-events", str(path), "--github-rest-budget", str(budget), "1000")
    assert set(calls) == set(range(1, count + 1))
    assert calls.count(count) == 1 and not launched
    assert pe.settled(root)[events[-1]["event_id"]]["outcome"] == "admitted"


def test_budget_gives_serial_pass_a_fresh_tick_after_exhaustion(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    from shantytown.pr_drain_budget import active
    root, _, _ = store
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"),
                                    repo="o/n", pr=7, head=HEAD, job="auto-merge", item="it-1",
                                    reason="review-satisfied")) + "\n")
    budgets = []
    monkeypatch.setenv("SHANTY_SERIAL_AUTO_ENQUEUE", "1")
    monkeypatch.setattr(cli, "_drain_serial", lambda a: budgets.append(active.get().remaining))
    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", lambda path:
                        {"resources": {"core": {"remaining": 5000}}} if path == "rate_limit" else [])
    for _ in range(2):
        assert _st(root, "--drain-events", str(path), "--github-rest-budget", "1", "1000") == cli.CANNOT_TELL
    assert budgets == [1] and not pe.settled(root)


def test_multi_repo_budget_bounds_live_wait_even_when_first_action_exhausts_quota():
    from shantytown.pr_drain_budget import Budget, Discovery, Exhausted, active

    live = set(range(1713, 1753))
    history = set(range(1, 202))
    events = [dict(repo=f"o/{i:02}", pr=1, event_id=f"other-{i}") for i in range(12)]
    events.extend(dict(repo="o/n", pr=n, event_id=str(n)) for n in history | live | {1753})
    settled = {"1753": {"outcome": "admitted"}}
    rows = [dict(Forge().info, number=n, mergeable_state="clean") for n in live | {1753, 1754}]
    first_selection, first_action = {}, {}

    def read(path):
        budget.debit(lambda: {"resources": {"core": {"remaining": 5000}}})
        return rows if path.startswith("repos/o/n/pulls?") else []

    for tick in range(60):
        budget = Budget(100, 1000)
        token = active.set(budget)
        try:
            scan = Discovery(read)
            scan.plan(events, settled, tick)
            assert budget.remaining == 87 and scan.deferred
            assert len(set(scan.selected)) == len(scan.selected) == 14
            for repo, n in scan.selected:
                first_selection.setdefault((repo, n), tick)
                if repo == "o/n" and n not in history:
                    for _ in range(3):
                        read("detail")
            # Even a held candidate that consumes every action read cannot
            # deny another candidate its own first turn.
            first_action.setdefault(scan.selected[0], tick)
            with pytest.raises(Exhausted):
                for _ in range(101):
                    read("action")
            assert budget.remaining == 0
        finally:
            active.reset(token)

    assert max(first_selection["o/n", n] for n in live) < 50
    assert max(first_action["o/n", n] for n in live) < 60
    assert ("o/n", 1753) in first_action and ("o/n", 1754) in first_action
    assert ("o/00", 1) in first_action


def _event_file(tmp_path, job, reason):
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, job), repo="o/n", pr=7,
                 head=HEAD, job=job, item="it-1", reason=reason)
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(event) + "\n")
    return event, str(path)


@pytest.mark.parametrize("outcome", ["admitted", "capped"])
def test_settled_review_records_why_the_auto_merge_event_waits(
        store, tmp_path, monkeypatch, capsys, outcome):
    """The merge gate still wants an approval, and the review it would recruit
    is already settled. That skip left nothing in the ledger or the output."""
    from test_ephemeral import _st
    root, panes, launched = store
    event, path = _event_file(tmp_path, "auto-merge", "review-satisfied")
    eid = event["event_id"]
    review = {**event, "job": "review", "event_id": pe.event_id("o/n", 7, HEAD, "review")}
    pe.settle(root, event, "refused", 1, "an earlier refusal")  # long past the TTL
    pe.settle(root, review, outcome, 2)
    approved = []
    def arm(*a):
        if not approved:
            raise auto.ReviewRequired("no non-author APPROVE on the current head: none")
        return "auto-merge", "armed"
    monkeypatch.setattr(cli, "_gh_json", no_open_prs)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    waits = lambda: [r for r in pe._ledger(root) if r["outcome"] == "review-awaited"]
    assert _st(root, "--drain-events", path, "--dry-run") == cli.OK
    assert not waits()
    for _ in range(2):
        assert _st(root, "--drain-events", path) == cli.OK
        assert "waiting auto-merge o/n#7" in capsys.readouterr().out
    assert len(waits()) == 1, "one record per reason, not one per drain"
    assert waits()[0]["event_id"] == eid
    assert "no non-author APPROVE" in waits()[0]["detail"] and outcome in waits()[0]["detail"]
    # Waiting for a review is not a refusal: its clock stops.
    assert eid not in pe.settled(root) and eid not in pe.first_refused(root)
    assert not launched
    approved.append(True)
    assert _st(root, "--drain-events", path) == cli.OK
    assert pe.settled(root)[eid]["outcome"] == "admitted"


HOUR = 3600
T0 = 1_800_000_000


def _label(event, hours, name="hold"):
    from datetime import datetime, timezone
    at = datetime.fromtimestamp(T0 + hours * HOUR, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"event": event, "label": {"name": name}, "created_at": at}


@pytest.mark.parametrize("job,reason", [("auto-merge", "review-satisfied"),
                                        ("review", "new-head-unreviewed")])
@pytest.mark.parametrize("case", ["held", "lifted", "short-hold", "other-label", "unreadable"])
def test_time_on_hold_does_not_expire_a_pending_event(
        store, tmp_path, monkeypatch, capsys, job, reason, case):
    from test_ephemeral import _st
    root, panes, launched = store
    event, path = _event_file(tmp_path, job, reason)
    eid = event["event_id"]
    rows = {"held": [_label("labeled", 1)],
            "lifted": [_label("labeled", 1), _label("unlabeled", 29)],
            "short-hold": [_label("labeled", 1), _label("unlabeled", 2)],
            "other-label": [_label("labeled", 1, "bug")],
            "unreadable": None}[case]
    def gh(path):
        if path.startswith("repos/o/n/issues/7/events?"):
            if rows is None:
                raise RuntimeError("HTTP 502")
            return rows
        return no_open_prs(path)
    clock = [T0]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **k: "none")
    ready = []
    def arm(*a):
        if not ready:
            raise eph.Refused("not admitted yet")
        return "auto-merge", "armed"
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    assert _st(root, "--drain-events", path) == cli.CANNOT_TELL
    clock[0] = T0 + 30 * HOUR
    capsys.readouterr()
    assert _st(root, "--drain-events", path) == cli.CANNOT_TELL
    err = capsys.readouterr().err
    if case in ("short-hold", "other-label"):
        # The clock still has a bound: 29 h or more off hold is past the TTL.
        assert pe.settled(root)[eid]["outcome"] == "expired"
        return
    assert eid not in pe.settled(root), err
    assert ("hold label state UNKNOWN" in err) == (case == "unreadable")
    if case == "lifted":
        # 28 h on hold: 24 h off hold is reached at hour 52, not before.
        clock[0] = T0 + 51 * HOUR
        assert _st(root, "--drain-events", path) == cli.CANNOT_TELL
        assert eid not in pe.settled(root)
        clock[0] = T0 + 52 * HOUR
        assert _st(root, "--drain-events", path) == cli.CANNOT_TELL
        assert pe.settled(root)[eid]["outcome"] == "expired"
        return
    ready.append(True)
    assert _st(root, "--drain-events", path) == cli.OK
    assert pe.settled(root)[eid]["outcome"] == "admitted"


def test_hold_seconds_joins_overlapping_labels_and_clips_to_the_wait():
    rows = [_label("unlabeled", 9, "do-not-merge"), _label("labeled", -5, "HOLD"),
            _label("labeled", 2, "do-not-merge"), _label("unlabeled", 4, "HOLD"),
            {"event": "closed"}, _label("labeled", 12)]
    assert pe.hold_seconds(rows, T0, T0 + 15 * HOUR) == 12 * HOUR
    assert pe.hold_seconds([], T0, T0 + HOUR) == 0


@pytest.mark.parametrize("row", [None, {}, {"event": "labeled"}, {"event": "labeled", "label": {}},
                                 {"event": "unlabeled", "label": {"name": "hold"}, "created_at": "soon"}])
def test_hold_seconds_refuses_a_malformed_history(row):
    with pytest.raises(ValueError):
        pe.hold_seconds([row], T0, T0 + HOUR)


@pytest.mark.parametrize("job,reason", [
    ("review", "new-head-unreviewed"), ("auto-merge", "review-satisfied")])
@pytest.mark.parametrize("prior", ["same", "other-head", "other-pr", "failed"])
def test_drain_completed_review_is_not_a_new_review_or_merge_authority(
        store, tmp_path, monkeypatch, job, reason, prior):
    from test_ephemeral import _st, _rec
    root, _, launched = store
    event, path = _event_file(tmp_path, job, reason)
    with (root / "shantytown.toml").open("a") as config:
        config.write('[ephemeral.harness_by_job]\nreview = "claude"\n')
    _rec(root, job="review", repo="o/n", pr=8 if prior == "other-pr" else 7,
         head="b"*40 if prior == "other-head" else HEAD, state="done",
         result={"verdict": "failed" if prior == "failed" else "approve", "at": 1})
    monkeypatch.setattr(cli, "_gh_json", no_open_prs)
    monkeypatch.setattr(cli, "_drain_event_pr_stale", lambda e, **kw: "")
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **kw: "none")
    disarmed = []
    def disarm(*args, **kw):
        disarmed.append(args)
        return "unarmed", "offline"
    monkeypatch.setattr(auto, "disarm", disarm)

    from test_workflow_approval import WorkflowForge
    forge = WorkflowForge()
    proof = dict(forge.proof, approved=False, approvals=[],
                 ignored=[{"why": "registration-not-chained-to-trust-root"}])

    def arm(a, repo, pr, head):
        return auto.arm(repo, pr, head, root=root, gh=forge.gh, run=forge.run,
                        review_mode="none", verdict=proof)

    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    assert _st(root, "--drain-events", path) == cli.OK
    if prior == "same":
        assert _st(root, "--drain-events", path) == cli.OK
        assert not disarmed and not launched and not forge.calls and not forge.comments
        assert event["event_id"] in pe.review_waits(root)
        assert event["event_id"] not in pe.settled(root)
        proof.update(forge.proof)
        assert _st(root, "--drain-events", path) == cli.OK
        assert pe.settled(root)[event["event_id"]]["outcome"] == "awaiting-lead-approval"
        assert not forge.calls and not launched
    else:
        assert disarmed and launched


def test_duplicate_review_check_respects_scope_and_changes():
    approval = dict(repo="o/n", pr=7, head=HEAD, job="review",
                    state="done", result={"verdict": "approve"})
    changes = dict(approval, result={"verdict": "request-changes"})
    key = (("o/n", 7), HEAD)
    assert not pe.completed_review_heads([dict(approval, state="live")])
    assert not pe.completed_review_heads([approval, changes])
    assert not pe.completed_review_heads([changes, approval])
    assert key in pe.completed_review_heads([approval, dict(changes, forge="forgejo")])
    assert key in pe.completed_review_heads([approval, dict(changes, repo="o/other")])


APPROVE, CHANGES = "approve", "changes"


def _hold_drain(store, tmp_path, monkeypatch, f, history, *, checks="queued"):
    """A review-required repository driven through the real drain and arm path.

    `history` is the signed verdict history the gate reads, oldest first."""
    from test_ephemeral import _st
    root, panes, launched = store
    disarmed = []

    def run(argv, **kw):
        if "--disable-auto" in argv:
            disarmed.append(argv)
            f.node["autoMergeRequest"] = None
            return CompletedProcess(argv, 0, "", "")
        if any("dequeuePullRequest(input:" in x for x in argv):
            disarmed.append(argv)
            f.node.update(isInMergeQueue=False, mergeQueueEntry=None)
            return CompletedProcess(argv, 0, '{"data":{"dequeuePullRequest":{"clientMutationId":null}}}', "")
        return f.run(argv, **kw)

    def gh(path):
        if "pulls?" in path:
            return []
        if path.endswith("/status"):
            return {"sha": HEAD, "state": "pending", "total_count": 1}
        if "/check-runs?" in path:
            return {"total_count": 1, "check_runs": [dict(head_sha=HEAD, status=checks, conclusion=None)]}
        return f.gh(path)

    def signed(a, repo, pr, node_id, head, **kw):
        rows = [dict(verdict=v, head=h, at=at, by=by) for v, h, at, by in history]
        here = [r for r in rows if r["head"] == head]
        return dict(approved=bool(here) and here[-1]["verdict"] == APPROVE,
                    blocking=[r for r in here[-1:] if r["verdict"] == CHANGES], history=rows)

    f.info["mergeable_state"] = "blocked"  # required checks have not finished
    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(auto.subprocess, "run", run)
    monkeypatch.setattr(cli, "_spawn_verdict_approval", signed)
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **k: "non-author")
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
                 head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(event) + "\n")
    return SimpleNamespace(root=root, launched=launched, disarmed=disarmed, eid=event["event_id"],
                           drain=lambda *extra: _st(root, "--drain-events", str(path), *extra))


def test_approved_under_a_hold_arms_once_after_the_hold_is_lifted(store, tmp_path, monkeypatch):
    f = Forge(); f.info["labels"] = [{"name": "hold"}]
    d = _hold_drain(store, tmp_path, monkeypatch, f, [(APPROVE, HEAD, "2026-01-01T00:00:00Z", "peer")])
    for _ in range(2):
        assert d.drain() == cli.CANNOT_TELL
        assert not f.calls and d.eid not in pe.settled(d.root)
    f.info["labels"] = []
    for _ in range(3):  # a replay finds the arm and requests nothing
        assert d.drain() == cli.OK
        assert len(f.calls) == 1
    assert f.node["autoMergeRequest"] and not d.launched


@pytest.mark.parametrize("case", ["newer-head", "changes-after", "changes-on-older-head",
                                  "no-verdict", "unreadable-verdict", "unreadable-labels"])
def test_a_lifted_hold_never_arms_without_the_newest_approve_at_this_head(
        store, tmp_path, monkeypatch, case):
    f = Forge(); f.info["labels"] = [{"name": "hold"}]
    history = [(APPROVE, HEAD, "2026-01-01T00:00:00Z", "peer")]
    d = _hold_drain(store, tmp_path, monkeypatch, f, history)
    assert d.drain() == cli.CANNOT_TELL
    f.info["labels"] = []
    if case == "newer-head":
        f.info["head"] = {**f.info["head"], "sha": "b" * 40}
        f.node["headRefOid"] = "b" * 40
    elif case == "changes-after":
        history.append((CHANGES, HEAD, "2026-01-02T00:00:00Z", "other"))
    elif case == "changes-on-older-head":
        history.append((CHANGES, "d" * 40, "2026-01-02T00:00:00Z", "other"))
    elif case == "no-verdict":
        history.clear()
    elif case == "unreadable-verdict":
        monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: None)
    elif case == "unreadable-labels":
        f.info["labels"] = None
    for _ in range(2):
        d.drain()
        assert not f.calls and f.node["autoMergeRequest"] is None


@pytest.mark.parametrize("queued", [False, True])
def test_a_hold_set_again_before_green_disarms_and_lifting_it_arms_again(
        store, tmp_path, monkeypatch, queued):
    """An admitted event was skipped while its PR carried a hold, so the arm it
    left behind merged a held PR at green."""
    f = Forge(); f.after = "queue" if queued else "auto"
    d = _hold_drain(store, tmp_path, monkeypatch, f, [(APPROVE, HEAD, "2026-01-01T00:00:00Z", "peer")])
    assert d.drain() == cli.OK and len(f.calls) == 1
    f.info["labels"] = [{"name": "hold"}]
    assert d.drain("--dry-run") == cli.CANNOT_TELL
    assert not d.disarmed, "a preview changes nothing"
    for _ in range(2):
        assert d.drain() == cli.CANNOT_TELL
        assert len(d.disarmed) == 1
        assert not f.node["autoMergeRequest"] and not f.node["isInMergeQueue"]
        assert d.eid not in pe.settled(d.root)
    f.info["labels"] = []
    assert d.drain() == cli.OK  # checks are still pending: GitHub owns that wait
    assert len(f.calls) == 2 and not d.launched
    assert pe.settled(d.root)[d.eid]["outcome"] == "admitted"


def test_an_unproved_arm_state_under_a_hold_is_unknown(store, tmp_path, monkeypatch, capsys):
    f = Forge()
    d = _hold_drain(store, tmp_path, monkeypatch, f, [(APPROVE, HEAD, "2026-01-01T00:00:00Z", "peer")])
    assert d.drain() == cli.OK
    f.info["labels"] = [{"name": "hold"}]
    f.node["isInMergeQueue"] = True  # no queue entry: inconsistent
    assert d.drain() == cli.CANNOT_TELL
    assert "reconciliation UNKNOWN" in capsys.readouterr().err
    assert len(f.calls) == 1 and not d.disarmed


def _listed(n, **over):
    return {**Forge().info, "number": n, "auto_merge": None, **over}


@pytest.mark.parametrize("outcome,over,first", [
    (None, {}, True),
    ("admitted", {}, True),
    ("admitted", {"labels": [{"name": "hold"}]}, True),
    ("admitted", {"labels": [{"name": "hold"}], "auto_merge": {"enabled_by": {}}}, True),
    ("admitted", {"auto_merge": {"enabled_by": {}}}, False),
    (None, {"labels": [{"name": "hold"}]}, False),
    (None, {"labels": None}, False),
    (None, {"draft": True}, False),
    (None, {"head": {"sha": "b" * 40}}, False),
    ("expired", {}, False),
])
def test_only_a_landing_request_that_can_act_goes_first(outcome, over, first):
    from shantytown.pr_drain_budget import _landing
    assert _landing(_listed(7, **over), {("o/n", 7, HEAD): outcome}, "o/n") is first
    assert not _landing(_listed(8, **over), {("o/n", 7, HEAD): outcome}, "o/n")


def _plans(landing, held=()):
    """The PRs each of 200 drains selects among 120 open ones, 16 at a time."""
    from shantytown.pr_drain_budget import Budget, Discovery, active
    numbers = range(1, 121)
    events = [dict(repo="o/n", pr=n, event_id=f"r{n}", job="review", head=HEAD) for n in numbers]
    events += [dict(repo="o/n", pr=n, event_id=f"m{n}", job="auto-merge", head=HEAD) for n in landing]
    rows = [_listed(n, labels=[{"name": "hold"}] if n in held else []) for n in numbers]
    out = []
    for tick in range(200):
        reads = []
        def read(path):
            reads.append(path)
            page = int(path.rsplit("=", 1)[1])
            return rows[(page - 1) * 100:page * 100]
        token = active.set(Budget(100, 1000))
        try:
            scan = Discovery(read)
            scan.plan(events, {}, tick)
        finally:
            active.reset(token)
        assert len(reads) == 2 and len(scan.selected) == len(set(scan.selected)) == 16
        out.append([n for _, n in scan.selected])
    return out


def test_a_lifted_hold_is_reached_by_the_next_drain_among_many_open_prs():
    """Its request was written, but the rotation passed it by for three drains."""
    assert not all(57 in picked for picked in _plans([57, 90], held=[57])), "held: its ordinary turn"
    assert all({57, 90} <= set(picked[:4]) for picked in _plans([57, 90]))


def test_landing_requests_that_are_always_refused_do_not_crowd_out_the_rest():
    ordinary, crowded = _plans([]), _plans(range(1, 61))
    # The first place is what guarantees a turn when one PR uses every read.
    assert [p[0] for p in crowded] == [p[0] for p in ordinary]
    assert {n for p in crowded for n in p} == set(range(1, 121))
    assert all(set(range(1, 61)) <= {n for p in crowded[t:t + 8] for n in p} for t in range(0, 192, 8))

@pytest.mark.parametrize("labels", [[{"name": "Hold"}], [{"name": "DO-NOT-MERGE"}], None, [{}], [{"name": " "}]])
def test_last_read_must_exclude_a_new_hold(labels):
    forge = Forge()

    def verdict():
        forge.info["labels"] = labels
        return ""

    with pytest.raises(eph.Refused, match="merge hold"):
        forge.arm(verdict={"approved": True}, veto=verdict)
    assert not forge.calls
