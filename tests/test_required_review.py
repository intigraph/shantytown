"""A green head that has to be reviewed and was not is not landed.

A lead asked for a held draft in a comment. The pull request opened ready,
without the label and without a review, and the ci-green lane merged it."""
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import (cli, ephemeral as eph, forge_lifecycle as lifecycle, hold_comment, pr_events as pe, pr_hold,
                        required_review, review_handoff, review_hold, task_checkpoint)
from shantytown.answer import Answer
from shantytown.files import FilesTracker
from shantytown.precompact import CHECKPOINT_MARKER
from shantytown.work_item import _comments

from test_ephemeral import _st, store  # noqa: F401
from test_forge_lifecycle import SHA, Lane, ci_green_event, event, holds, paged  # noqa: F401
from test_review_gate import OLD, record, review

BASE, NEXT_BASE = 'b' * 40, 'd' * 40
JOBS = {'new-head-unreviewed': 'review', 'review-satisfied': 'auto-merge', 'green-and-approved': 'merge',
        'ci-green': 'merge'}
# The events that the drain lands through `land`, without the classifier.
NATIVE = ('new-head-unreviewed', 'review-satisfied', 'green-and-approved')
WRITER, REVIEWER = 'eph-task-abc123', 'eph-review-aaa111'
PEERS = 'roles/vpn_server/defaults/main.yml'
ORDER = ('Queueing this now.\n- OPEN THE PULL REQUEST AS A DRAFT AND ADD THE LABEL `hold` IN THE SAME STEP. '
         'Draft and hold come off only after an independent review approves the exact head.')


@pytest.fixture
def source(tmp_path):
    """A real repository: git itself answers for the protected paths."""
    home = tmp_path / 'source'
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    home.mkdir()

    def git(*args):
        return subprocess.run(['git', '-C', str(home), '-c', 'user.name=t', '-c', 'user.email=t@example.test',
                               *args], capture_output=True, text=True, env=env)

    def commit(files, *parent):
        if parent:
            assert git('checkout', '-q', '--detach', *parent).returncode == 0
        for name, text in files.items():
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).write_text(text)
        assert git('add', '-A').returncode == 0
        assert git('commit', '-q', '-m', 'x').returncode == 0
        return git('rev-parse', 'HEAD').stdout.strip()
    git('init', '-q')
    return SimpleNamespace(git=git, commit=commit)


class Landing(Lane):
    """The fake forge and pr-risk, with the pull request of a job in a real repository."""

    def __init__(self, tmp_path, source):
        super().__init__(tmp_path)
        self.source, self.branch, self.base = source, 'crew/topic', BASE
        self.classified, self.changed, self.timeline = lambda: None, {}, []
        self.commits(None)

    def commits(self, listed, changed=PEERS):
        base = self.source.commit({PEERS: 'peers: []\n', **({pr_hold.LIST: listed} if listed is not None else {})})
        self.shas = {BASE: base, SHA: self.source.commit({changed: 'peers: [one]\n'}, base)}

    def request(self, path):
        if '/timeline?' in path:
            if isinstance(self.timeline, Exception):
                raise self.timeline
            return self.timeline if path.startswith('repos/owner/repo/issues/7/') else []
        info = super().request(path)
        if isinstance(info, dict) and 'head' in info:
            info['head']['ref'], info['base']['sha'] = self.branch, self.base
            info.update(self.changed)
        return info

    def run(self, argv, **kwargs):
        if argv[0] == 'git' and argv[3] in ('diff', 'ls-tree', 'show'):
            words = []
            for word in argv[3:]:
                for fake, real in self.shas.items():
                    word = word.replace(fake, real)
                words.append(word)
            return self.source.git(*words)
        if 'classify' in argv:
            self.classified()
        return super().run(argv, **kwargs)


@pytest.fixture
def drain(store, source, monkeypatch, tmp_path, holds, capsys):  # noqa: F811
    """The real drain, tracker, ledger and git; only the forge, pr-risk and the graph are fakes."""
    root, _, launched = store
    monkeypatch.setenv('SHANTY_LANDING_AUTHOR', 'landing-bot')
    tracker = FilesTracker(root / 'items')
    item = tracker.create('the work item').id
    wire = dict(ci_green_event(), item=item)
    stream = tmp_path / 'events.jsonl'
    stream.write_text(json.dumps(wire) + '\n')
    fake, policy = Landing(tmp_path, source), SimpleNamespace(mode='none', asked=0)
    real, native = lifecycle.land_ci_green, lifecycle.land

    def rows(*args, **kwargs):
        policy.asked += 1
        if isinstance(policy.mode, Exception):
            raise policy.mode
        return [{'mode': policy.mode}] if policy.mode else []
    monkeypatch.setattr('shantytown.crew_rules.named_rows', rows)
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: fake.request)
    monkeypatch.setattr(lifecycle, 'land_ci_green', lambda *a, **kw: real(
        *a, **dict(kw, checkout=fake.checkout, request=paged(fake.request), run=fake.run)))
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: fake.checkout)
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **kw: native(
        *a, **dict(kw, request=paged(fake.request), run=lambda *c, **k: fake.run(*c, **k))))
    spawned, command = [], cli._cmd_spawn

    def spawn(ns):
        if not getattr(ns, 'ephemeral', False):
            return command(ns)                                # the drain itself
        spawned.append((ns.job, ns.pr, ns.head))
        return cli.OK
    monkeypatch.setattr(cli, '_cmd_spawn', spawn)

    def offer(*reasons):
        """Replace the stream. `run().settled` then answers for the first event."""
        wires = [dict(event(job=JOBS[reason]), reason=reason, item=item) for reason in reasons]
        stream.write_text(''.join(json.dumps(row) + '\n' for row in wires))
        first[0] = wires[0]
    first = [wire]

    def run(*extra):
        rc = _st(root, '--drain-events', str(stream), *extra)
        out = capsys.readouterr()
        return SimpleNamespace(rc=rc, out=out.out + out.err, spawned=list(spawned),
                               merged=any('--execute' in c for c in fake.calls),
                               settled=pe.settled(root).get(pe.parse(json.dumps(first[0]))['event_id']))
    return SimpleNamespace(run=run, root=root, tracker=tracker, fake=fake, policy=policy, item=item, offer=offer,
                           say=lambda text: _comments(tracker, item, text))


def not_landed(result, *words):
    assert not result.merged and result.settled is None       # offered again
    assert all(word in result.out for word in words), result.out


def unknown(result, *words):
    not_landed(result, 'held ', 'UNKNOWN', 'let a review job APPROVE', *words)
    assert result.rc == cli.CANNOT_TELL and result.spawned == []


def job(name=WRITER, **over):
    """The ledger record of the job that wrote this head."""
    return dict(dict(name=name, job='task', item='st-1', repo='owner/repo', pr=7, head=SHA, forge='forgejo',
                     harness='claude', state=eph.DONE, spawned_at=1.0,
                     result=dict(verdict='done', cause='report', at=2.0, summary='x')), **over)


# Missing: nobody has reviewed this head.

def test_replay_a_head_whose_review_was_only_asked_for_in_a_comment(drain):
    """Green, no draft, no label, no review, policy `none`, no list of protected paths."""
    drain.say(ORDER)
    result = drain.run()
    not_landed(result, 'independent review required', drain.item, 'no review of this head is recorded')
    assert drain.fake.helper_calls() == []                    # not even classified
    assert result.spawned == [('review', 7, SHA)]             # the review that was missing starts


def test_nothing_demands_a_review_so_the_head_lands(drain):
    drain.say('Ephemeral task: DONE. PR: owner/repo#7.')
    result = drain.run()
    assert result.merged and result.settled['outcome'] == 'admitted' and result.spawned == []


# Stale, rejected, current.

def test_only_an_approve_of_exactly_this_head_is_a_review(drain):
    drain.say(ORDER)
    record(drain.tracker, review('approve', REVIEWER, head=OLD))
    not_landed(drain.run(), f'the APPROVE of {REVIEWER} is for head {OLD[:12]}')
    record(drain.tracker, review('approve', 'eph-review-bbb222'), receipt=False)
    not_landed(drain.run(), 'is for an UNKNOWN head')
    record(drain.tracker, review('failed', 'eph-review-ccc222'))
    not_landed(drain.run())
    record(drain.tracker, review('approve', 'eph-review-ddd222'))
    assert drain.run().merged


@pytest.mark.parametrize('verdict', ['request-changes', 'blocked'])
def test_a_rejection_is_named_before_the_missing_review(drain, verdict):
    drain.say(ORDER)
    record(drain.tracker, review('approve', REVIEWER))
    evidence = record(drain.tracker, review(verdict))
    result = drain.run()
    not_landed(result, 'held ', verdict.upper(), f'evidence {evidence}')
    assert 'independent review required' not in result.out and result.spawned == []


def test_the_writer_cannot_approve_its_own_head():
    row = dict(job=WRITER, verdict='approve', head=SHA, evidence='st-2', at=1.0)
    assert required_review.approval([row], SHA, WRITER) == (False, f'{WRITER} approved its own change')
    assert required_review.approval([row, dict(row, job=REVIEWER)], SHA, WRITER) == (True, '')
    assert required_review.approval([dict(row, job=REVIEWER), row], SHA, WRITER) == (True, '')
    blocked = dict(row, job=REVIEWER, verdict='blocked', head=None)
    assert required_review.approval([dict(row, job=REVIEWER), blocked], SHA, WRITER)[0] is False


# Where the demand can stand.

def test_a_protected_path_needs_a_review(drain):
    drain.fake.commits('roles/vpn_server/\n')
    not_landed(drain.run(), PEERS, pr_hold.LIST)
    record(drain.tracker, review('approve', REVIEWER))
    assert drain.run().merged


@pytest.mark.parametrize('changed', [dict(draft=True), dict(labels=[dict(name='hold')])])
def test_a_hold_that_waits_only_for_a_review_still_needs_it(drain, changed):
    """The list's release line ends a hold on another forge. Here a person lifts
    the draft and the label, and neither of the two is the review."""
    drain.fake.commits(f'{pr_hold.RELEASE_LINE}\nroles/vpn_server/\n')
    drain.fake.branch = f'wt/{WRITER}'
    policy = dict(sources=['protected'], review_only=False, release=pr_hold.INDEPENDENT_REVIEW)
    eph.write(drain.root, job(publication=dict(repo='owner/repo', pr=7, hold_policy=policy)))
    not_landed(drain.run(), 'independent review required', PEERS,
               f'job {WRITER} was launched or published with a hold')
    record(drain.tracker, review('approve', REVIEWER))
    drain.fake.changed = changed
    not_landed(drain.run(), 'a person marks it ready and lifts the hold')
    drain.fake.changed = {}
    assert drain.run().merged


def test_a_change_cannot_take_itself_off_the_list(drain):
    drain.fake.commits(f'{pr_hold.LIST}\nroles/vpn_server/\n', changed=pr_hold.LIST)
    not_landed(drain.run(), 'independent review required', pr_hold.LIST)


def test_a_path_that_is_not_listed_is_exempt(drain):
    drain.fake.commits('roles/vpn_server/\n', changed='docs/page.md')
    assert drain.run().merged


@pytest.mark.parametrize('mode', ['non-author', None, 'nonne'])
def test_the_repository_policy_needs_a_review(drain, mode):
    drain.policy.mode = mode
    not_landed(drain.run(), 'the review policy of owner/repo is non-author')


@pytest.mark.parametrize('over', [
    dict(hold=True), dict(publication=dict(repo='owner/repo', pr=7, hold_policy=dict(sources=['manual']))),
    dict(end_publication=dict(pr=7, hold=dict(set=False, reason='label failed')))])
def test_a_hold_asked_for_at_launch_survives_a_lost_label(drain, over):
    drain.fake.branch = f'wt/{WRITER}'
    eph.write(drain.root, job(**over))
    not_landed(drain.run(), f'job {WRITER} was launched or published with a hold')


def test_an_ordinary_job_record_demands_nothing(drain):
    drain.fake.branch = f'wt/{WRITER}'
    eph.write(drain.root, job(publication=dict(repo='owner/repo', pr=7, hold_policy=dict(sources=[]))))
    assert drain.run().merged


def test_the_item_of_the_job_is_read_too(drain):
    """The event can name another item than the one that the job worked on."""
    other = drain.tracker.create('other', description='The pull request opens as a draft with hold.').id
    drain.fake.branch = f'wt/{WRITER}'
    eph.write(drain.root, job(item=other))
    not_landed(drain.run(), f'{other} says "opens as a draft with hold"')


# The same demand on a host that has only the shared result.

LAUNCH_HOLD = f'job {WRITER} was launched or published with a hold'
NO_HOLD, PROTECTED = dict(sources=[], review_only=True), dict(sources=['protected'], review_only=False)


def own(**over):
    """The receipt of a job that opened its own pull request: no word about a hold."""
    return dict(dict(repo='owner/repo', pr=7, branch=f'wt/{WRITER}', head=SHA, verified=True), **over)


def complete(policy=NO_HOLD, **over):
    """The record of a job whose pull request st itself opened at the end."""
    return job(**dict(dict(publication=own(hold_policy=policy), end_publication=dict(
        state='published', pr=7, head=SHA, final=True, hold_policy=policy)), **over))


def old(text):
    """The result as st wrote it before the headline said anything about the hold."""
    first, _, rest = text.partition('\n')
    return first.partition('; launch hold: ')[0] + '\n' + rest


def member(text):
    """The result of one haul member: same title and author, only the job's words."""
    return f'{WRITER} done: {text}'


@pytest.fixture
def elsewhere(drain, monkeypatch):
    """The job ran on another host. Here stands only what that host wrote on the tracker."""
    drain.fake.branch = f'wt/{WRITER}'
    rows = []
    monkeypatch.setattr(FilesTracker, 'pull_request_records', lambda self, address, name:
                        Answer.complete_read(list(rows), how='test'), raising=False)

    def write(*texts, author=WRITER, at=2.0):
        rows[:] = [dict(kind='run', author=author, item=drain.item, text=text, at=at) for text in texts]
    return write


@pytest.fixture
def held_job(source, tmp_path, monkeypatch):
    """A --hold job that opened its own pull request, ended by the real preserve()."""
    def end(verdict):
        git, root = source.git, tmp_path / 'other-host'
        base = source.commit({'module.py': 'one\n'})
        assert git('checkout', '-q', '-b', f'wt/{WRITER}').returncode == 0
        head = source.commit({'module.py': 'two\n'})
        rec = job(workspace=str(tmp_path / 'source'), worktree_base_sha=base, head=head, hold=True,
                  hold_details=dict(hold_comment.DEFAULT), state=eph.LIVE, publication=own(head=head), pr=None)
        root.mkdir()
        eph.write(root, rec)
        monkeypatch.setattr(task_checkpoint, 'publish', lambda *a, **k: (_ for _ in ()).throw(OSError('forge')))
        monkeypatch.setattr(review_hold, 'take_over', lambda *a: '')
        task_checkpoint.preserve(root, rec, verdict=verdict, summary='the change')
        rec = dict(eph.read(root, WRITER), state=eph.DONE, result=dict(
            verdict=verdict, cause='report', at=2.0, summary='the change'))
        assert 'hold' not in rec['publication'] and 'hold_policy' not in rec['publication']
        return rec
    return end


@pytest.mark.parametrize('verdict', ['failed', 'done'])
@pytest.mark.parametrize('host', ['own', 'other'])
def test_a_launch_hold_stops_the_landing_on_every_host(drain, elsewhere, held_job, verdict, host):
    """Ended failed, or DONE with a failed publish: the receipt shows no hold.
    The host of the job held the head, and every other host merged it."""
    rec = held_job(verdict)
    if host == 'own':
        eph.write(drain.root, rec)
    else:
        elsewhere(eph.report_text(rec))
    result = drain.run()
    not_landed(result, 'independent review required', LAUNCH_HOLD)
    assert result.spawned == [('review', 7, SHA)]
    record(drain.tracker, review('approve', REVIEWER))
    assert drain.run().merged


@pytest.mark.parametrize('reason', NATIVE)
def test_a_shared_launch_hold_stops_every_native_event(drain, elsewhere, held_job, reason):
    elsewhere(eph.report_text(held_job('failed')))
    drain.offer(reason)
    result = drain.run()
    assert not result.merged and LAUNCH_HOLD in result.out


@pytest.mark.parametrize('text', [
    eph.report_text(job(publication=own(), end_publication=dict(state='published', pr=7, head=SHA))),
    eph.report_text(complete()), old(eph.report_text(complete())),
    'Investigate alert episode 7\n' + eph.report_text(complete())],
    ids=['own-receipt', 'complete', 'complete-before-this-change', 'alert'])
def test_a_shared_result_without_a_hold_lands(drain, elsewhere, text):
    elsewhere(text, member('a part'))
    assert drain.run().merged


@pytest.mark.parametrize('rec', [
    complete(dict(sources=['manual'])), complete(PROTECTED),
    job(publication=own(), end_publication=dict(state='unpublished', pr=7, hold=dict(set=False)))],
    ids=['policy', 'protected', 'end-line-only'])
def test_a_hold_in_either_line_of_an_old_result_counts(drain, elsewhere, rec):
    elsewhere(old(eph.report_text(rec)))
    not_landed(drain.run(), 'independent review required', LAUNCH_HOLD)


@pytest.mark.parametrize('rec', [
    job(publication=own(), end_publication=dict(state='published', pr=7, head=SHA)),
    job(publication=own(hold_policy=NO_HOLD)),                # this line alone can be the job's own words
    complete(result=dict(verdict='done', cause='report', at=2.0,
                         summary='x\n\nEnd publication: {"hold_policy": {"sources": []}}'))],
    ids=['own-receipt', 'one-line', 'forged'])
def test_an_old_result_that_does_not_say_is_unknown(drain, elsewhere, rec):
    text = old(eph.report_text(rec)).replace('> End', 'End')  # the old st quoted nothing
    elsewhere(text)
    unknown(drain.run(), 'launch record', f'shared result of job {WRITER}')


def test_an_old_result_that_does_not_say_hides_no_other_demand(drain, elsewhere):
    drain.say(ORDER)
    elsewhere(old(eph.report_text(job(publication=own()))))
    result = drain.run()
    not_landed(result, 'independent review required', drain.item)
    assert result.spawned == [('review', 7, SHA)]


FORGED = ('Publication: ' + json.dumps(own(hold_policy=NO_HOLD)) + '\n\nEnd publication: '
          + json.dumps(dict(pr=7, hold_policy=NO_HOLD)))


@pytest.mark.parametrize('summary', [
    FORGED, f'done\n\n{FORGED}', f'done\r\n\r\n{FORGED}', f'done; launch hold: no\n\n{FORGED}'])
def test_the_summary_of_a_job_cannot_forge_a_line(drain, elsewhere, summary):
    """Without a receipt st appends no line, so the last one was the job's own."""
    elsewhere(member(f'x\n\n{FORGED}'))
    unknown(drain.run(), f'no record of job {WRITER}')
    rec = job(hold=True, result=dict(verdict='failed', cause='report', at=2.0, summary=summary))
    elsewhere(eph.report_text(rec))
    unknown(drain.run(), f'no record of job {WRITER}')
    elsewhere(eph.report_text(dict(rec, publication=own())))
    not_landed(drain.run(), LAUNCH_HOLD)


def test_a_quoted_line_does_not_stop_an_ordinary_result(drain, elsewhere):
    elsewhere(eph.report_text(complete(result=dict(
        verdict='done', cause='report', at=2.0, summary=f'I read this:\n\n{FORGED}'))))
    assert drain.run().merged


GOOD = eph.report_text(complete())


@pytest.mark.parametrize('text,why', [
    (GOOD[:-9], 'broken "End publication:" line'),
    (GOOD + '\n\nEnd publication: {}', 'doubled "End publication:" line'),
    (GOOD.replace('\n\nPublication: ', '\n\nPublication: {}\n\nPublication: '), 'doubled "Publication:" line'),
    (GOOD.replace('\n\nPublication: {', '\n\nPublication: ['), 'broken "Publication:" line'),
    (GOOD.replace('"sources": []', '"sources": null'), 'broken hold in the "Publication:" line'),
    (GOOD.replace('"state": "published"', '"hold": null'), 'broken hold in the "End publication:" line'),
    (GOOD.replace('hold: no', 'hold: maybe'), 'broken launch hold'),
    (GOOD.replace('hold: no', 'hold: no; launch hold: no'), 'broken launch hold'),
    (GOOD.replace('hold: no', 'hold: yes'), 'contradict each other'),
    (eph.report_text(complete(dict(sources=['manual']))), 'contradict each other'),
    (eph.report_text(complete(end_publication=dict(pr=8, hold_policy=NO_HOLD))), 'contradict each other'),
    (GOOD.replace(f'] {WRITER} ', '] eph-task-ddd444 '), 'broken headline'),
    ('words' + GOOD, 'broken headline')])
def test_a_broken_shared_result_is_unknown(drain, elsewhere, text, why):
    assert text != GOOD
    elsewhere(text)
    unknown(drain.run(), 'launch record', why)
    elsewhere(text, GOOD)                                     # a good one beside it settles nothing
    unknown(drain.run(), 'launch record', why)


def test_somebody_elses_words_are_no_shared_result(drain, elsewhere):
    elsewhere(GOOD, author='somebody')
    unknown(drain.run(), f'no record of job {WRITER}')


# Unavailable: held, never landed and never settled.

def test_an_unreadable_policy_is_unknown(drain):
    drain.policy.mode = TimeoutError('graph')
    unknown(drain.run(), 'repository review policy', 'repo_review_mode', 'TimeoutError')
    record(drain.tracker, review('approve', REVIEWER))
    assert drain.run().merged                                 # a proven review settles it


def test_an_unusable_list_is_unknown(drain):
    drain.fake.commits('# nothing listed\n')
    unknown(drain.run(), 'protected paths', 'it has no pattern')


def test_a_missing_base_commit_is_unknown(drain):
    drain.fake.base = None
    unknown(drain.run(), 'the forge gave no base commit')


def test_a_job_without_a_record_is_unknown(drain):
    drain.fake.branch = f'wt/{WRITER}'
    unknown(drain.run(), 'launch record', f'no record of job {WRITER}')


def test_an_unreadable_item_is_unknown(drain):
    path = drain.tracker._path(drain.item)
    path.write_text(json.dumps(dict(json.loads(path.read_text()), comments=[{'body': 'a', 'text': 'b'}])))
    unknown(drain.run(), f'work item {drain.item}', 'a comment on')


def test_unread_reviews_start_no_second_review():
    def fail():
        raise OSError('store')
    state, why = required_review.state(
        dict(repo='owner/repo', pr=7, head=SHA, forge='forgejo', item=None),
        dict(head=dict(ref='topic', sha=SHA), base=dict(sha=BASE)),
        git=None, mode=lambda: 'the review policy is non-author', records=list, tracker=fail,
        api=fail, role_of=fail)
    assert state == required_review.UNKNOWN and 'required: the review policy' in why and 'OSError: store' in why


# Drift: what changed while the classifier ran.

def during_classify(drain, change):
    def once():
        drain.fake.classified = lambda: None
        change()
    drain.fake.classified = once


def test_a_demand_made_during_the_classifier_stops_the_execute(drain):
    during_classify(drain, lambda: drain.say(ORDER))
    not_landed(drain.run(), 'independent review required')
    assert len(drain.fake.helper_calls()) == 2                # classified and dry-run, not executed


def test_an_approval_withdrawn_during_the_classifier_stops_the_execute(drain):
    drain.say(ORDER)
    record(drain.tracker, review('approve', REVIEWER))
    during_classify(drain, lambda: record(drain.tracker, review('request-changes')))
    not_landed(drain.run(), 'REQUEST-CHANGES')


def test_a_list_that_arrives_with_a_new_base_stops_the_execute(drain):
    def move():
        old = drain.fake.shas
        drain.fake.commits('roles/vpn_server/\n')
        drain.fake.shas = {**old, NEXT_BASE: drain.fake.shas[BASE], SHA: drain.fake.shas[SHA]}
        drain.fake.base = NEXT_BASE
    during_classify(drain, move)
    not_landed(drain.run(), pr_hold.LIST)
    assert len([c for c in drain.fake.calls if 'fetch' in c]) == 2


@pytest.mark.parametrize('change', ['label', 'draft', 'head'])
def test_a_pull_request_that_changed_during_the_classifier_is_not_landed(drain, change):
    moved = {'label': dict(labels=[dict(name='hold')]), 'draft': dict(draft=True),
             'head': dict(head=dict(sha=OLD, repo=dict(full_name='owner/repo')))}[change]
    during_classify(drain, lambda: drain.fake.changed.update(moved))
    result = drain.run()
    assert not result.merged and result.settled is None
    assert ('PR/head/hold binding unproved' if change == 'head' else 'draft or carries a hold') in result.out


@pytest.mark.parametrize('name', ['ci-green', 'review-satisfied'])
@pytest.mark.parametrize('part,value', [
    ('draft', None), ('labels', None), ('labels', [None]), ('labels', [{}]), ('draft', 'absent'), ('labels', 'absent')])
def test_an_answer_without_draft_or_labels_is_unknown(drain, name, part, value):
    """It read as an open pull request without a hold."""
    request = drain.fake.request

    def partial(path):
        info = request(path)
        if isinstance(info, dict) and 'head' in info:
            info = {**info, part: value}
            if value == 'absent':
                del info[part]
        return info
    drain.fake.request = partial
    drain.offer(name)
    result = drain.run()
    not_landed(result, 'held ', 'draft state or labels of the PR UNKNOWN')
    assert result.rc == cli.CANNOT_TELL and result.spawned == []


# The other landing. With policy `none` a review event lands too, and the emitter
# also sends one when it could not read the policy. It can come before ci-green.

def test_a_review_event_before_ci_green_does_not_land_a_head_that_needs_a_review(drain):
    drain.say(ORDER)
    drain.offer('new-head-unreviewed', 'ci-green')
    result = drain.run()
    assert not result.merged and 'independent review required' in result.out, result.out
    assert result.spawned == [('review', 7, SHA)]             # one review, not one per event


def test_a_review_event_alone_does_not_land_a_rejected_head(drain):
    evidence = record(drain.tracker, review('request-changes'))
    drain.offer('new-head-unreviewed')
    result = drain.run()
    not_landed(result, 'held ', 'REQUEST-CHANGES', f'evidence {evidence}')
    assert result.spawned == []


@pytest.mark.parametrize('reason', NATIVE)
def test_every_native_event_waits_for_the_required_review(drain, reason):
    drain.fake.commits('roles/vpn_server/\n')
    drain.offer(reason)
    result = drain.run()
    assert not result.merged and PEERS in result.out and result.spawned == [('review', 7, SHA)]


@pytest.mark.parametrize('reason', NATIVE)
def test_every_native_event_still_lands_what_it_may(drain, reason):
    drain.offer(reason)
    result = drain.run()                                      # nothing demands a review
    assert result.merged and result.settled['outcome'] == 'admitted' and result.spawned == []


def test_a_native_event_lands_a_head_that_was_approved(drain):
    drain.say(ORDER)
    drain.fake.commits('roles/vpn_server/\n')
    record(drain.tracker, review('approve', REVIEWER))
    drain.offer('review-satisfied')
    assert drain.run().merged
    assert not [c for c in drain.fake.calls if c[0] == 'git']  # the proof needs no checkout


def test_a_native_event_holds_on_what_it_cannot_read(drain, monkeypatch):
    drain.offer('review-satisfied')
    drain.policy.mode = TimeoutError('graph')
    unknown(drain.run(), 'repository review policy', 'TimeoutError')
    drain.policy.mode = 'none'
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    unknown(drain.run(), 'protected paths', 'needs a local checkout')


def test_a_native_event_holds_on_unread_reviews(drain, monkeypatch):
    drain.offer('new-head-unreviewed')
    monkeypatch.setattr('shantytown.files.review_results', lambda *a: (_ for _ in ()).throw(OSError('store')))
    result = drain.run()
    not_landed(result, 'held ', 'UNKNOWN', 'OSError: store')
    assert result.rc == cli.CANNOT_TELL and result.spawned == []


def second_look(drain, change):
    """Make a change after the first look at the protected paths, before the execute."""
    run = drain.fake.run

    def once(argv, **kwargs):
        done = run(argv, **kwargs)
        if argv[0] == 'git' and argv[3] == 'diff':
            drain.fake.run = run
            change()
        return done
    drain.fake.run = once


@pytest.mark.parametrize('change,words', [
    (lambda drain: drain.say(ORDER), 'independent review required'),
    (lambda drain: record(drain.tracker, review('request-changes')), 'REQUEST-CHANGES'),
    (lambda drain: drain.fake.changed.update(labels=[dict(name='hold')]), 'draft or carries a hold'),
    (lambda drain: drain.fake.changed.update(head=dict(sha=OLD, repo=dict(full_name='owner/repo'))),
     'PR/head/hold binding unproved')])
def test_a_native_landing_asks_again_before_the_execute(drain, change, words):
    drain.offer('review-satisfied')
    second_look(drain, lambda: change(drain))
    not_landed(drain.run(), words)


def test_a_native_preview_reports_the_missing_review_and_fetches_nothing(drain):
    drain.say(ORDER)
    drain.offer('new-head-unreviewed')
    result = drain.run('--dry-run')
    not_landed(result, 'independent review required')
    assert drain.fake.calls == [] and result.spawned == []


# The words, and the preview.

@pytest.mark.parametrize('text', [
    'It opens with hold.', 'opens as a draft with hold', 'open its pull request with a hold', 'OPEN with label hold',
    'Open the PR with the hold label.', 'OPEN THE PULL REQUEST AS A DRAFT AND ADD THE LABEL `hold` NOW'])
def test_words_that_ask_for_a_hold(text):
    assert pr_hold.asked(text)


@pytest.mark.parametrize('text', [
    'It opens with a holding page.', 'Open pull requests hold the lane.', 'opened without a hold label',
    'Open the file and hold the lock.', None])
def test_words_that_do_not(text):
    assert not pr_hold.asked(text)


def test_a_checkpoint_that_quotes_a_session_asks_for_nothing(drain):
    drain.say(f'{CHECKPOINT_MARKER} transcript: the other one opens with a hold')
    assert drain.run().merged


def test_a_comment_can_order_the_review_without_a_label(drain):
    drain.say('This must not be merged before an independent review.')
    not_landed(drain.run(), 'independent review required')


def test_a_preview_reports_the_missing_review_and_writes_nothing(drain):
    drain.say(ORDER)
    result = drain.run('--dry-run')
    not_landed(result, 'independent review required')
    assert drain.fake.calls == [] and result.spawned == []


# Every way into the two landing functions. What changes after the first look must
# still stop the execute, whichever gate sees it and whoever asked for the landing.

LANES = ('ci-green', *NATIVE, 'approve', 'late-approve')
APPROVER = 'eph-review-eee555'


@pytest.fixture
def lane(drain, monkeypatch, tmp_path, holds):  # noqa: F811
    """Land through one entry point, with `late` done after the whole first look."""
    def start(name, late=lambda: None, **over):
        ends = name in ('approve', 'late-approve')
        helper, seen = cli._landing_required, []

        def first_look(*args):
            ask = helper(*args)

            def state(info, git):
                answer = ask(info, git)
                if not seen:
                    seen.append(info)
                    late()
                return answer
            return state
        if name == 'ci-green':                                # minutes of work follow its first look
            during_classify(drain, late)
        else:
            monkeypatch.setattr(cli, '_landing_required', first_look)
        if not ends:
            drain.offer(name)
            result = drain.run()
            return SimpleNamespace(merged=result.merged, out=result.out, settled=result.settled)
        rec = dict(job(APPROVER, job='review', item=drain.item, state=eph.LIVE if name == 'approve' else eph.DONE,
                       result=None if name == 'approve' else dict(verdict='approve', cause='report', at=2.0)), **over)
        args = SimpleNamespace(root=drain.root)
        if name == 'approve':
            eph.write(drain.root, rec)
            try:
                out = str(cli._spawn_land_approval(args, rec, SHA, review_job=rec))
            except Exception as error:  # noqa: BLE001 - as its callers do
                out = cli._spawn_landing_failure(error)
        else:
            record(drain.tracker, dict(rec, result=dict(rec['result'], summary='fine')))
            eph.write(drain.root, dict(
                rec, landing=dict(state='unproved', head=SHA, error=cli.REVIEW_COMMENT_LANDING_HELD),
                review_comment=dict(state='posted', verdict='approve', head=SHA, at=2.0)))
            eph.bind_review_target(drain.root, dict(name=APPROVER, forge='forgejo', repo='owner/repo', pr=7, head=SHA))
            out = cli._spawn_land_queued_approval(args, APPROVER, [])
        return SimpleNamespace(merged=any('--execute' in c for c in drain.fake.calls), out=out, settled=None)
    return start


@pytest.mark.parametrize('name', LANES)
def test_every_lane_lands_a_head_that_nothing_stops(lane, name):
    result = lane(name)
    assert result.merged, result.out


@pytest.mark.parametrize('name', LANES)
@pytest.mark.parametrize('kind', ['label', 'file'])
def test_a_late_hold_stops_every_lane(lane, drain, holds, name, kind):  # noqa: F811
    result = lane(name, (holds / 'forgejo-owner-repo').touch if kind == 'file'
                  else lambda: drain.fake.changed.update(labels=[dict(name='hold')]))
    assert not result.merged and result.settled is None
    assert ('merge hold forgejo-owner-repo present' if kind == 'file' else 'carries a hold') in result.out


@pytest.mark.parametrize('name', LANES)
def test_a_late_rejection_stops_every_lane(lane, drain, name):
    result = lane(name, lambda: record(drain.tracker, review('request-changes')))
    assert not result.merged and result.settled is None and 'REQUEST-CHANGES at this head' in result.out


@pytest.mark.parametrize('name', LANES)
def test_an_unreviewed_new_head_stops_every_lane(lane, drain, name):
    """The head moved and nobody has read the new one; an APPROVE of the old one is no review of it."""
    moved = dict(head=dict(sha=OLD, repo=dict(full_name='owner/repo')))
    result = lane(name, lambda: drain.fake.changed.update(moved))
    assert not result.merged and result.settled is None and 'PR/head/hold binding unproved' in result.out


@pytest.mark.parametrize('name', ('ci-green', *NATIVE))
def test_a_late_demand_for_a_review_stops_every_event(lane, drain, name):
    result = lane(name, lambda: drain.say(ORDER))
    assert not result.merged and 'independent review required' in result.out


@pytest.mark.parametrize('name', LANES)
def test_a_classifier_that_pauses_late_stops_every_lane(lane, drain, monkeypatch, name):
    """Currency was proved once, before minutes of classifying, and by one lane only."""
    result = lane(name, lambda: monkeypatch.setattr(
        lifecycle.classifier_currency, 'read', lambda path: (None, 'UNKNOWN: behind main')))
    assert not result.merged and result.settled is None
    assert 'classifier-currency: UNKNOWN: behind main' in result.out
    assert 'seconds{reason="classifier-currency"} 0' not in lifecycle.landing_metrics(drain.root)


@pytest.mark.parametrize('kind', ['label', 'file'])
def test_a_hold_set_during_the_last_review_reads_stops_the_execute(drain, holds, kind):  # noqa: F811
    """The reads of the last look take time too: the hold is read after all of them."""
    drain.offer('review-satisfied')
    asked, real = [], drain.fake.run

    def run(argv, **kwargs):
        if argv[0] == 'git' and argv[3] == 'diff':
            asked.append(argv)
            if len(asked) == 2:
                if kind == 'file':
                    (holds / 'ALL').touch()
                else:
                    drain.fake.changed.update(labels=[dict(name='hold')])
        return real(argv, **kwargs)
    drain.fake.run = run
    not_landed(drain.run(), 'hold')
    assert len(asked) == 2


def test_an_approve_does_not_need_itself_on_the_tracker_first(lane, drain):
    """The landing runs before the job's own result is written. It lifts an older
    rejection as the recorded one will, and it is the review that was asked for."""
    drain.say(ORDER)
    record(drain.tracker, review('request-changes'))
    assert lane('approve').merged


@pytest.mark.parametrize('fault', ['running', 'unread'])
def test_an_approve_waits_for_other_reviews(lane, drain, monkeypatch, fault):
    if fault == 'running':
        eph.write(drain.root, job('eph-review-fff666', job='review', state=eph.LIVE, result=None))
    else:
        monkeypatch.setattr('shantytown.files.review_results', lambda *a: (_ for _ in ()).throw(OSError('store')))
    result = lane('approve')
    assert not result.merged
    assert ('not finished: eph-review-fff666' if fault == 'running' else 'UNKNOWN (OSError: store)') in result.out


# A review that st asked for by itself (review_handoff). Its APPROVE is an opinion on
# the head. It lifts no hold: not one on the pull request, and not one that only a
# job's record still shows.

SELF = dict(recruit=dict(review_handoff.RECRUIT))
ENDS = ('approve', 'late-approve')


@pytest.mark.parametrize('name', ENDS)
@pytest.mark.parametrize('shown', [dict(draft=True, labels=[dict(name='hold')]), dict(draft=True),
                                   dict(labels=[dict(name='hold')]), dict(labels=[dict(name='Hold')])], ids=str)
def test_a_self_requested_approve_leaves_a_held_draft(lane, drain, name, shown):
    drain.fake.changed.update(shown)
    result = lane(name, **SELF)
    assert not result.merged and drain.fake.calls == []
    assert 'a person lifts them' in result.out and 'unproved' not in result.out
    landing = (eph.read(drain.root, APPROVER) or {}).get('landing') or {}
    assert name == 'approve' or landing['state'] == 'held'    # the state that reaches a lead


@pytest.mark.parametrize('asked', [SELF, {}], ids=['self-requested', 'asked-for'])
@pytest.mark.parametrize('host', ['own', 'other'])
def test_only_an_approve_that_was_asked_for_answers_a_launch_hold(lane, drain, elsewhere, held_job, host, asked):
    """Label and draft state are gone; the hold stands only in the job's record."""
    rec = held_job('failed')
    if host == 'own':
        eph.write(drain.root, rec)
    else:
        elsewhere(eph.report_text(rec))
    result = lane('approve', **asked)
    if asked:
        assert not result.merged and f'the hold of job {WRITER} (kind review) is not released' in result.out
    else:
        assert result.merged, result.out


@pytest.mark.parametrize('asked', [SELF, {}], ids=['self-requested', 'asked-for'])
@pytest.mark.parametrize('host', ['own', 'other'])
@pytest.mark.parametrize('label', ['hold', 'Hold', 'do-not-merge'])
def test_a_late_label_wins_over_every_approve(lane, drain, elsewhere, host, asked, label):
    rec = complete()
    eph.write(drain.root, rec) if host == 'own' else elsewhere(eph.report_text(rec))
    late = []

    def hold():
        late.append(label)
        drain.fake.changed.update(labels=[dict(name=label)])
    result = lane('approve', hold, **asked)
    assert late and not result.merged and 'carries a hold' in result.out


@pytest.mark.parametrize('name', ENDS)
def test_a_self_requested_approve_lands_what_nothing_holds(lane, name):
    """Once a person has lifted both, and nothing else demands a review. The job
    that is landing is still live here; it must not wait for itself."""
    result = lane(name, **SELF)
    assert result.merged, result.out


REPAIRER = 'eph-task-ddd444'


@pytest.mark.parametrize('host', ['own', pytest.param('other', marks=pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="another host reads only the shared result of the branch's own job, not that of a repair job"))])
def test_the_hold_of_a_repair_job_on_another_jobs_branch(drain, elsewhere, monkeypatch, host):
    """A --hold repair of a pull request that another job opened. Its label was lost,
    and the work item does not ask for a hold. The host of the repair holds the head;
    every other host lands it unreviewed. Strict, so a fix turns this red and
    forces the marker off."""
    opened = complete()
    repair = job(REPAIRER, hold=True, publication=own(hold=dict(set=True), hold_policy=dict(sources=['manual'])))
    if host == 'own':
        eph.write(drain.root, opened)
        eph.write(drain.root, repair)
    else:
        elsewhere(eph.report_text(opened))
        record(drain.tracker, dict(repair, item=drain.item))
        read = FilesTracker.pull_request_records

        def both(self, address, name):
            rows = read(self, address, name).exact()
            return Answer.complete_read([*rows, dict(rows[0], author=REPAIRER, text=eph.report_text(repair))],
                                        how='test')
        monkeypatch.setattr(FilesTracker, 'pull_request_records', both)
    result = drain.run()
    assert not result.merged, result.out


@pytest.mark.parametrize('kept', ['label', 'item'])
def test_a_repair_jobs_hold_reaches_other_hosts_by_label_or_item(drain, elsewhere, kept):
    """What still stops that head there: the label itself, or the words on the item."""
    elsewhere(eph.report_text(complete()))
    if kept == 'label':
        drain.fake.changed.update(labels=[dict(name='hold')])
    else:
        drain.say(ORDER)
    assert not drain.run().merged
