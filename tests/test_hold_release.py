"""An APPROVE says that a head was reviewed. It does not say that its hold was released.

Two heads showed the gap, both with the label lost: one landed at a later event on
the APPROVE of a review that st had started by itself, and one whose hold waited
for a decision landed on an ordinary APPROVE. The tables run every way into a
landing, on the host of the job and on one that reads only the shared results."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

import test_decision_execution as signing
from shantytown import (cli, decision_execution as de, ephemeral as eph, gate_verdict, hold_comment,
                        landing_disposition, landing_handoff, pr_events as pe, pr_hold, required_review,
                        review_handoff, review_hold, workflow_approval)
from shantytown.answer import Answer
from shantytown.files import FilesTracker

from test_ephemeral import _st, store  # noqa: F401
from test_forge_lifecycle import SHA, holds  # noqa: F401
from test_pr_auto_merge import HEAD
from test_required_review import (APPROVER, NATIVE, NO_HOLD, REVIEWER, WRITER, complete, drain, elsewhere,  # noqa: F401
                                  job, lane, not_landed, old, own, source, unknown)
from test_review_changes_binding import ReviewForge, a_for, no_identity_service, signed  # noqa: F401
from test_review_gate import OLD, record, review

DECISION = dict(kind='decision', reason='waits for a decision', until='decision')
DETAILS = {'review': dict(hold_comment.DEFAULT), 'decision': DECISION, None: None}
SELF = dict(recruit=dict(review_handoff.RECRUIT))
# Label events come after the record of the job, which ends at 2.0.
SET, GONE, AGAIN = 1000, 2000, 3000
HELD = [dict(name='hold')]


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def label(number, added, at, name='hold'):
    return dict(id=number, type='label', body='1' if added else '', created_at=iso(at), label=dict(name=name))


def push(number, head, at, *before):
    return dict(id=number, type='pull_push', created_at=iso(at),
                body=json.dumps(dict(is_force_push=False, commit_ids=[*before, head])))


RELEASED = [label(11, True, SET), label(12, False, GONE)]
SHOWN = {'shown': [label(11, True, SET)], 'lost': [], 'released': RELEASED,
         'set again': [*RELEASED, label(13, True, AGAIN)]}


def held(kind, **over):
    """The record of a job that was launched with a hold of this kind."""
    details = DETAILS[kind]
    return complete(pr_hold.policy(True, details, ''), **dict(dict(
        hold=True, **(dict(hold_details=details) if details else {})), **over))


def approved(tracker, origin, monkeypatch, **over):
    """A recorded APPROVE, and who wanted that review as its result says it."""
    rec = review('approve', REVIEWER, **dict(over, **(SELF if origin == 'self' else {})))
    with monkeypatch.context() as patch:
        if origin is None:                                    # an older st did not say
            patch.setattr(eph, 'review_origin', lambda rec: '', raising=False)
        record(tracker, rec)


def lands(origin, kind, shown):
    if shown in ('shown', 'set again'):
        return False
    if shown == 'released':
        return kind != 'decision'                             # and that one needs its disposition
    return origin == 'asked' and kind == 'review'


@pytest.fixture
def place(drain, elsewhere):  # noqa: F811
    """Put the record of the job on this host, or only its shared result."""
    def put(host, rec, **over):
        drain.fake.branch = f'wt/{WRITER}'
        if host == 'own':
            eph.write(drain.root, rec)
        else:
            elsewhere(eph.report_text(rec), **over)
    return put


HOSTS = pytest.mark.parametrize('host', ['own', 'other'])
CASES = [(origin, kind, shown) for origin in ('asked', 'self', None) for kind in DETAILS for shown in SHOWN]


@HOSTS
@pytest.mark.parametrize('origin,kind,shown', CASES)
@pytest.mark.parametrize('name', ['approve', 'late-approve', 'ci-green', *NATIVE])
def test_forgejo(lane, drain, place, monkeypatch, name, origin, kind, shown, host):  # noqa: F811
    at_once = name in ('approve', 'late-approve')
    if at_once and origin is None:
        pytest.skip('a live job always knows who asked for it')
    place(host, held(kind))
    drain.fake.timeline = SHOWN[shown]
    if shown in ('shown', 'set again'):
        drain.fake.changed.update(labels=HELD)
    if not at_once:
        approved(drain.tracker, origin, monkeypatch)
    result = lane(name, **(SELF if at_once and origin == 'self' else {}))
    assert result.merged is lands(origin, kind, shown), result.out
    if not result.merged:
        assert result.settled is None                         # a later release still finds it on offer


# The same table on the forge with a merge queue, directly before the arm.

BRANCH = f'wt/{WRITER}'


class Pull(ReviewForge):
    """A ready pull request of a job, without a label, as the arm finds it."""

    def __init__(self):
        super().__init__()
        self.node['autoMergeRequest'] = None
        self.info['head']['ref'] = BRANCH

    def show(self, rows):
        self.events = [dict(id=row['id'], event='labeled' if row['body'] else 'unlabeled', label=row['label'],
                            created_at=row['created_at'], actor=dict(login=self.login)) for row in rows]


@pytest.fixture
def github(tmp_path, monkeypatch):
    signed(monkeypatch, {'approved': True, 'blocking': []})
    tracker = FilesTracker(tmp_path / 'items')
    item, fake = tracker.create('the work item').id, Pull()
    reader = lambda *a, **k: [{'mode': 'non-author'}]  # noqa: E731
    arm = cli._spawn_auto_merge

    def put(host, rec):
        rec = json.loads(json.dumps(rec).replace('owner/repo', 'o/n').replace(SHA, HEAD))
        rec.update(forge='github', item=item)
        if host == 'own':
            eph.write(tmp_path, rec)
        else:
            row = dict(kind='run', author=WRITER, item=item, text=eph.report_text(rec), at=2.0)
            monkeypatch.setattr(FilesTracker, 'pull_request_records', lambda self, address, name:
                                Answer.complete_read([row], how='test'), raising=False)

    def go(at_once, **over):
        monkeypatch.setattr(cli, '_gh_json', fake.gh)
        monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a, **k: arm(
            *a, gh=fake.gh, run=fake.run, quipu=object(), review_reader=reader, **k))
        try:
            if at_once:
                rec = dict(name=APPROVER, job='review', repo='o/n', pr=7, head=HEAD, forge='github', **over)
                out = cli._spawn_land_approval(a_for(tmp_path), rec, HEAD)
            else:
                out = cli._spawn_auto_merge(a_for(tmp_path), 'o/n', 7, HEAD)
        except eph.Refused as error:
            out = error
        return SimpleNamespace(armed=fake.node['autoMergeRequest'] is not None, out=out)
    return SimpleNamespace(put=put, go=go, fake=fake, tracker=tracker, root=tmp_path, item=item)


@HOSTS
@pytest.mark.parametrize('origin,kind,shown', CASES)
@pytest.mark.parametrize('at_once', [True, False], ids=['approve', 'event'])
def test_github(github, monkeypatch, at_once, origin, kind, shown, host):
    if at_once and origin is None:
        pytest.skip('a live job always knows who asked for it')
    github.put(host, held(kind))
    github.fake.show(SHOWN[shown])
    if shown in ('shown', 'set again'):
        github.fake.info['labels'] = list(HELD)
    if not at_once:
        approved(github.tracker, origin, monkeypatch, repo='o/n', head=HEAD, forge='github')
    result = github.go(at_once, **(SELF if at_once and origin == 'self' else {}))
    assert result.armed is lands(origin, kind, shown), result.out


def test_github_lands_an_ordinary_job_after_one_read_of_its_history(github, monkeypatch):
    """The control: no hold, so nobody has to release anything and no comment is read for it."""
    github.put('own', complete())
    github.fake.events = [dict(id=5, event='labeled', label=dict(name='keep'), created_at=iso(SET))]
    monkeypatch.setattr(hold_comment, 'notices', lambda *a: pytest.fail('read the comments'))
    asked, gh = [], github.fake.gh
    github.fake.gh = lambda path: asked.append(path) or gh(path)
    assert github.go(False).armed
    assert len([path for path in asked if '/events?' in path]) == 1


@pytest.mark.parametrize('events,why', [
    (None, 'the label history could not be read'),
    ([dict(id=5, event='labeled', label=None, created_at=iso(SET))], 'the label history is ambiguous'),
    ([dict(id=5, event='unlabeled', label=dict(name='hold'), created_at=iso(SET))], 'that was not set before')])
def test_a_history_that_proves_nothing_holds_a_head_without_any_recorded_hold(github, events, why):
    github.put('own', complete())
    github.fake.events = events
    result = github.go(False)
    assert not result.armed and why in str(result.out)


def test_github_holds_a_job_without_a_record_until_it_is_released(github):
    result = github.go(False)
    assert not result.armed and f'no record of job {WRITER}' in str(result.out)


@pytest.mark.parametrize('path', ['merge job', 'workflow approval'])
def test_the_other_github_lanes_ask_too(github, monkeypatch, tmp_path, path):
    github.put('own', held('order'))
    asked = []
    if path == 'merge job':
        eph.write(tmp_path, dict(name='eph-merge-ccc333', job='merge', repo='o/n', pr=7, head=HEAD, item='st-1'))
        monkeypatch.setattr(eph, 'merge_gate', lambda *a, **k: '')
        monkeypatch.setattr(eph, 'record_merge_gate_decision', lambda *a: None)
        monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a, **k: 'none')
        monkeypatch.setattr(cli, '_spawn_merge_outcome', lambda *a, **k: ('unarmed', ''))
        args = SimpleNamespace(root=tmp_path, dry_run=False, head=HEAD)
        gh = lambda path: {} if path.endswith(('/check-runs?per_page=100', '/status')) else github.fake.gh(path)  # noqa: E731
        with pytest.raises(eph.Refused, match='is not released'):
            cli._spawn_merge_locked(args, 'eph-merge-ccc333', gh=gh, run=lambda *a, **k: asked.append(a), quipu=object())
    else:
        monkeypatch.setattr(workflow_approval, 'ready', lambda *a, **k: (github.fake.info, 'PR_1', 'main'))
        monkeypatch.setattr(workflow_approval.auto, 'observe', lambda *a, **k: ('unarmed', ''))
        monkeypatch.setattr(workflow_approval.auto, '_enable', lambda *a, **k: asked.append(a))
        with pytest.raises(eph.Refused, match='is not released'):
            workflow_approval.approve(
                tmp_path, 'o/n#7', HEAD, actor='ellie', role_of=lambda name: 'lead', gh=github.fake.gh,
                verdict=None, released=lambda *a: cli._spawn_released(a_for(tmp_path), *a, gh=github.fake.gh))
    assert asked == []


DETAILS['order'] = dict(kind='order', reason='waits for another change', until='owner/other#3')


# Controls that must still land.

@pytest.mark.parametrize('origin', ['asked', 'self', None])
def test_an_approve_without_any_hold_lands(drain, place, monkeypatch, origin):  # noqa: F811
    place('other', complete())
    approved(drain.tracker, origin, monkeypatch)
    drain.fake.timeline = OSError('forge')
    unknown_hold(drain.run(), 'the label history could not be read (OSError: forge)')
    drain.fake.timeline = [push(3, SHA, 500), label(4, True, 600, 'keep')]
    assert drain.run().merged


@HOSTS
def test_after_an_explicit_release_a_self_requested_approve_is_review_enough(drain, place, monkeypatch, host):  # noqa: F811
    place(host, held('review'))
    approved(drain.tracker, 'self', monkeypatch)
    result = drain.run()
    not_landed(result, 'kind review) is not released', 'the label history shows no hold')
    drain.fake.timeline = RELEASED
    result = drain.run()
    assert result.merged and result.spawned == []             # and no second review


def test_a_release_does_not_replace_the_review(drain, place):  # noqa: F811
    place('own', held('review'))
    drain.fake.timeline = RELEASED
    result = drain.run()
    not_landed(result, 'independent review required', 'no review of this head is recorded')
    assert 'After it, set the hold label' not in result.out   # only the review is missing
    assert result.spawned == [('review', 7, SHA)]


@pytest.mark.parametrize('kind', sorted(hold_comment.KINDS - {'review', 'decision'}))
def test_every_other_kind_needs_the_release_event_alone(drain, place, monkeypatch, kind):  # noqa: F811
    details = dict(kind=kind, reason='waits', until='owner/other#3')
    place('other', complete(pr_hold.policy(True, details, ''), hold=True, hold_details=details))
    approved(drain.tracker, 'asked', monkeypatch)
    not_landed(drain.run(), f'kind {kind}) is not released')
    drain.fake.timeline = RELEASED
    assert drain.run().merged


@HOSTS
@pytest.mark.parametrize('release', [pr_hold.INDEPENDENT_REVIEW, ''])
def test_a_protected_path_is_released_by_its_review_only_when_its_list_says_so(drain, place, monkeypatch, host, release):  # noqa: F811
    policy = dict(sources=['protected'], review_only=False, **(dict(release=release) if release else {}))
    place(host, complete(policy))
    approved(drain.tracker, 'asked', monkeypatch)
    assert drain.run().merged is bool(release)


def test_a_rejection_ends_the_right_of_an_older_approve():
    row = dict(job=REVIEWER, verdict='approve', head=SHA, asked=True)
    assert required_review.asked_for([row], SHA, WRITER)
    assert required_review.asked_for([row, dict(row, asked=False)], SHA, WRITER)
    for other in (dict(row, verdict='blocked', head=None), dict(row, verdict='request-changes')):
        assert not required_review.asked_for([row, other, dict(row, asked=False)], SHA, WRITER)
    for wrong in (dict(row, head=OLD), dict(row, job=WRITER), dict(row, asked=None)):
        assert not required_review.asked_for([wrong], SHA, WRITER)


# The release event: this pull request, this head, newer than every hold.

UNPLACED = 'not proved that this head was current'


@pytest.mark.parametrize('rows,why', [
    ([label(1, True, 0), label(2, False, 1)], 'before the newest recorded hold'),
    ([label(1, True, 0), label(2, False, 2)], 'before the newest recorded hold'),     # the same second is not newer
    ([*RELEASED, label(13, True, AGAIN)], 'the newest event in the label history sets the hold'),
    ([*RELEASED, push(13, SHA, AGAIN)], None),
    ([push(3, OLD, 500), *RELEASED], UNPLACED),
    ([push(3, OLD, 500), *RELEASED, push(13, SHA, AGAIN)], UNPLACED),                 # released on an earlier head
    ([push(3, SHA, 500), push(4, OLD, 600), *RELEASED, push(13, SHA, AGAIN)], UNPLACED),
    ([push(3, OLD, 400), push(4, SHA, 500, OLD), *RELEASED], None),
    ([dict(push(3, SHA, 500), body='odd'), *RELEASED], UNPLACED),
    ([], 'the label history shows no hold'),
    ([label(12, False, GONE)], 'ambiguous (a removed label that was not set before)'),
    ([*RELEASED, label(13, False, AGAIN)], 'ambiguous (a removed label that was not set before)'),
    ([label(11, True, GONE), label(12, False, SET)], 'ambiguous (events whose ids and times disagree'),
    ([label(11, True, SET), label(11, False, GONE)], 'ambiguous (events whose ids and times disagree'),
    ([RELEASED[0], dict(RELEASED[1], created_at='yesterday')], 'ambiguous (an event without a usable time'),
    ([RELEASED[0], dict(RELEASED[1], created_at='2027-01-02T10:00:00')], 'ambiguous (an event without a usable time'),
    ([RELEASED[0], dict(RELEASED[1], id=None)], 'ambiguous (an event without a usable time or id'),
    ([RELEASED[0], dict(RELEASED[1], label=None)], 'ambiguous (a label event without a label'),
    ([RELEASED[0], dict(RELEASED[1], body='0')], 'ambiguous (a label event that does not say'),
    ([*RELEASED, {}], 'ambiguous (an event without a type'),
    ([RELEASED[0], dict(RELEASED[1], pull_request_url='https://forge.example/owner/repo/pulls/8')],
     'ambiguous (an event of another pull request'),
    ([*RELEASED, label(13, True, AGAIN, 'keep'), dict(id=14, type='comment')], None)])
def test_which_removal_is_a_release(drain, place, monkeypatch, rows, why):  # noqa: F811
    place('other', held(None))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = rows
    result = drain.run()
    if why is None:
        assert result.merged, result.out
    else:
        not_landed(result, 'held ', why)
        assert result.rc == (cli.CANNOT_TELL if 'ambiguous' in why else cli.OK)


def test_an_unread_history_is_unknown_and_nobody_is_asked_to_decide(drain, place, monkeypatch):  # noqa: F811
    place('own', held('order'))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = OSError('forge')
    result = drain.run()
    not_landed(result, 'held ', 'the label history could not be read (OSError: forge)')
    assert result.rc == cli.CANNOT_TELL and decisions(drain) == []


def test_a_release_on_another_pull_request_is_none(drain, place, monkeypatch):  # noqa: F811
    place('own', held('order'))
    approved(drain.tracker, 'asked', monkeypatch)
    read = drain.fake.request
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: (
        (RELEASED if '/issues/8/' in path else []) if '/timeline?' in path else read(path)))
    not_landed(drain.run(), 'the label history shows no hold')


def test_a_forced_push_on_github_makes_an_older_head_unproved(github, monkeypatch):
    github.put('own', held('order'))
    github.fake.show(RELEASED)
    github.fake.events.insert(0, dict(id=5, event='head_ref_force_pushed', created_at=iso(500)))
    result = github.go(False)
    assert not result.armed and UNPLACED in str(result.out)
    github.fake.events[0]['created_at'] = iso(1)              # older than the record that names this head
    assert github.go(False).armed


@pytest.mark.parametrize('change,why', [
    (dict(result=None, state=eph.LIVE), 'has not ended'),
    (dict(result=dict(verdict='done', cause='report', summary='x')), 'has no usable time')])
def test_a_record_without_a_time_is_never_older_than_a_release(drain, place, monkeypatch, change, why):  # noqa: F811
    place('own', held('order', **change))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = [push(3, SHA, 500), *RELEASED]
    unknown_hold(drain.run(), why)


def test_a_shared_result_without_a_time_is_never_older_than_a_release(drain, place, monkeypatch):  # noqa: F811
    place('other', held('order'), at=None)
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = [push(3, SHA, 500), *RELEASED]
    unknown_hold(drain.run(), 'has no usable time')


def unknown_hold(result, *words):
    not_landed(result, 'held ', *words)
    assert result.rc == cli.CANNOT_TELL and result.spawned == []


def test_a_newer_hold_of_a_repair_ends_an_older_release(drain, place, monkeypatch):  # noqa: F811
    place('own', held('order'))
    eph.write(drain.root, job('eph-task-ddd444', hold=True, hold_details=DETAILS['order'], publication=own(),
                              result=dict(verdict='done', cause='report', at=2500.0, summary='x')))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = RELEASED
    not_landed(drain.run(), 'before the newest recorded hold')
    drain.fake.timeline = [*RELEASED, label(13, True, AGAIN), label(14, False, AGAIN + 1)]
    assert drain.run().merged


def test_a_label_set_again_before_the_execute_stops_it(lane, drain, place, monkeypatch):  # noqa: F811
    """The last look asks again, for the release and not only for the label."""
    place('own', held('order'))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = RELEASED
    result = lane('review-satisfied', lambda: setattr(drain.fake, 'timeline', SHOWN['set again']))
    assert not result.merged and 'sets the hold' in result.out


# A decision also needs the administrator's own signature.

LINE = f'Landing disposition: forgejo owner/repo#7@{SHA} may land'
LATE = AGAIN + 1000                                           # the deadline that each choice signs
NO_PROOF, BY_HAND = 'who wrote a disposition cannot be verified here', landing_disposition.BY_ADMINISTRATOR


def line(head=SHA, what='may land', repo='owner/repo', pr=7, forge='forgejo'):
    return f'Landing disposition: {forge} {repo}#{pr}@{head} {what}'


class Desk:
    """A made-up administrator key, the policy that names it, and the store with the receipts."""

    def __init__(self, item, path):
        self.sign, self.cose = signing.signer()
        self.item, self.path, self.receipts, self.reads = item, path, {}, 0
        self.policy = signing.policy(self.cose, administrator='boss')
        self.install()

    def install(self, **over):
        self.path.write_text(json.dumps(dict(vars(self.policy), schema=de.SCHEMA, enabled=True) | over))
        self.path.chmod(0o600)

    def choose(self, option=LINE, at=AGAIN, item=None, key=None, **reply):
        """The executor's ruling comment for one signed choice, whose receipt the store keeps."""
        sign, cose = key or (self.sign, self.cose)
        item, nonce = item or self.item, f'{len(self.receipts) + 1:064x}'
        body = json.dumps(signing.challenge(self.policy)).replace(signing.NONCE, nonce).replace(
            signing.ITEM, self.policy.item_prefix + item)
        body = json.loads(body) | dict(expires_at=LATE)
        next(d for d in body['proposal']['datums'] if d['p'].endswith('optionLabel'))['o']['value'] = option
        answer = signing.reply(sign, cose, body) | dict(receipt_iri=de.RECEIPT + nonce) | reply
        answer['receipt']['recorded_at'] = at
        self.receipts[nonce] = answer
        stamp = datetime.fromtimestamp(at, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        return dict(author='executor', created_at=iso(at), text=de.ruling(
            de.Choice(de.RECEIPT + nonce, item, 7, option, self.policy.actor, stamp)))

    def receipt(self, nonce):
        self.reads += 1
        if isinstance(self.receipts[nonce], Exception):
            raise self.receipts[nonce]
        return self.receipts[nonce]


@pytest.fixture
def desk(drain, place, monkeypatch, tmp_path):  # noqa: F811
    """An approved and released head whose hold waits for a decision, on a host with a policy."""
    place('other', held('decision'))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.fake.timeline = RELEASED
    for name, card in dict(chief=dict(role='lead'), gone=dict(role='administrator', retired=True)).items():
        (drain.root / 'crew' / f'{name}.json').write_text(json.dumps(card))
    desk = Desk(drain.item, tmp_path / 'decision-policy.json')
    monkeypatch.setattr(de, 'POLICY_PATH', desk.path)
    monkeypatch.setattr(de, 'POLICY_OWNER', desk.path.stat().st_uid)
    monkeypatch.setattr(de, '_port', lambda server: desk)
    desk.store = SimpleNamespace(graph='urn:g:items', quipu_url='https://graph.example/')
    monkeypatch.setattr(FilesTracker, 'prove_store', lambda self: desk.store, raising=False)
    path = drain.tracker._path(drain.item)
    receipt = [dict(row, id=0) for row in json.loads(path.read_text())['comments']]

    def write(*rows):
        rows = receipt + [dict(dict(id=n, author='chief', created_at=iso(AGAIN), text=LINE), **row)
                          for n, row in enumerate(rows, 1)]
        path.write_text(json.dumps(dict(json.loads(path.read_text()), comments=rows)))
        return drain.run()
    desk.write = write
    return desk


def test_a_decision_lands_after_approve_release_and_the_administrators_signature(desk):
    assert desk.write(desk.choose()).merged and desk.reads


NONE, WITHDRAWN = 'has no disposition for this head', 'was withdrawn'
OTHER, UNSIGNED = NONE + '; there is one for another pull request or head', 'the name of its author proves nothing'
ELSE = 'is for another choice than the comment says'


def edited(row, old, new):
    return dict(row, text=row['text'].replace(old, new))


@pytest.mark.parametrize('rows,why', [
    (lambda d: [], NONE),
    # A name on a comment, whoever it names.
    (lambda d: [dict(author='chief')], UNSIGNED), (lambda d: [dict(author='boss')], UNSIGNED),
    (lambda d: [dict(author=WRITER)], UNSIGNED), (lambda d: [dict(author=None)], UNSIGNED),
    # Text that somebody copied or changed.
    (lambda d: [edited(d.choose(), 'Operator', '> Operator')], NONE),
    (lambda d: [edited(d.choose(), 'Operator', 'I read this:\nOperator')], NONE),
    (lambda d: [d.choose(item='st-999')], ELSE),
    (lambda d: [edited(d.choose(line(OLD)), OLD, SHA)], ELSE),
    (lambda d: [edited(d.choose('Ship it'), 'Ship it', LINE)], ELSE),
    (lambda d: [edited(d.choose(), 'Verified actor: urn:human:operator', 'Verified actor: me')], ELSE),
    (lambda d: [edited(d.choose(), 'Answer receipt: urn:quipu:attest:', 'Answer receipt: ')], 'is not proved'),
    (lambda d: [edited(d.choose(), 'Answer receipt: ', 'Receipt: ')], UNSIGNED),
    # Another key, and an answer that the store no longer stands behind.
    (lambda d: [d.choose(key=signing.signer())], 'signed by a key this executor does not pin'),
    (lambda d: [d.choose(key=(signing.signer()[0], d.cose))], 'signature does not verify'),
    (lambda d: [d.choose(verified=False)], 'no verified receipt'),
    (lambda d: [d.choose(at=LATE)], 'outside its signed deadline'),
    # Another subject.
    (lambda d: [d.choose(line(OLD))], OTHER), (lambda d: [d.choose(line(pr=8))], OTHER),
    (lambda d: [d.choose(line(repo='owner/other'))], OTHER), (lambda d: [d.choose(line(forge='github'))], OTHER),
    (lambda d: [d.choose(line(SHA[:12]))], NONE), (lambda d: [d.choose(LINE + ' not')], NONE),
    # Too old, or taken back.
    (lambda d: [d.choose(at=SET)], 'is older than the newest hold'),
    (lambda d: [d.choose(), d.choose(line(what='withdrawn'), at=AGAIN + 1)], WITHDRAWN),
    (lambda d: [d.choose(), dict(text=line(what='withdrawn'), author=WRITER)], WITHDRAWN),
    (lambda d: [dict(text=line(what='withdrawn'), created_at='soon'), d.choose()], WITHDRAWN),
    (lambda d: [d.choose(), dict(text=line(what='withdrawn'), created_at=iso(AGAIN + 1)), d.choose()], WITHDRAWN)])
def test_what_is_no_disposition(desk, rows, why):
    result = desk.write(*rows(desk))
    not_landed(result, 'held ', 'kind decision) is not released', why, f'sign the choice "{LINE}"')
    assert result.rc == cli.OK


@pytest.mark.parametrize('before', [
    lambda d: [dict(text=line(what='withdrawn'))], lambda d: [dict(text=line(OLD))], lambda d: [d.choose(at=SET)],
    lambda d: [dict(author=WRITER)], lambda d: [d.choose(key=signing.signer())]])
def test_a_later_signature_counts(desk, before):
    assert desk.write(*before(desk), desk.choose(at=AGAIN + 1)).merged


def test_a_changed_copy_does_not_hide_the_good_comment(desk):
    good = desk.choose()
    assert desk.write(good, edited(good, 'Item revision: 7', 'Item revision: 8')).merged


def test_a_signature_from_the_future_ends_no_later_hold(desk, monkeypatch):
    row = desk.choose()
    monkeypatch.setattr(landing_disposition.time, 'time', lambda: AGAIN - 1)
    not_landed(desk.write(row), 'has a time that is still to come')


def test_a_hold_set_again_after_the_signature_needs_a_new_one(desk, drain):  # noqa: F811
    drain.fake.timeline = [*RELEASED, label(13, True, AGAIN + 10), label(14, False, AGAIN + 20)]
    not_landed(desk.write(desk.choose()), 'is older than the newest hold')
    assert desk.write(desk.choose(), desk.choose(at=AGAIN + 11)).merged


def test_a_signature_does_not_replace_the_release_event(desk, drain):  # noqa: F811
    drain.fake.timeline = []
    not_landed(desk.write(desk.choose()), 'the label history shows no hold')


def test_a_signature_does_not_replace_the_review(desk, drain, monkeypatch):  # noqa: F811
    monkeypatch.setattr(required_review.review_gate, 'recorded', lambda *a: [])
    not_landed(desk.write(desk.choose()), 'independent review required')


def test_an_unread_receipt_is_unknown_and_nobody_is_asked_to_decide(desk, drain):  # noqa: F811
    row = desk.choose()
    desk.receipts[f'{1:064x}'] = OSError('store')
    unknown_hold(desk.write(row), 'the signed receipt could not be read (OSError: store)')
    assert decisions(drain) == []


def test_many_false_pointers_cost_a_few_reads(desk):
    desk.write(*(desk.choose(key=signing.signer()) for _ in range(9)))
    assert 0 < desk.reads <= 2 * landing_disposition._MOST


def shared_key(desk, monkeypatch):
    """The key that serves every agent of the host, pinned as the administrator's."""
    desk.sign, desk.cose = signing.signer('eddsa')
    desk.policy = signing.policy(desk.cose, administrator='boss')
    desk.install()
    monkeypatch.setattr(gate_verdict, 'trusted_signers', lambda: {'st-host': desk.cose[10:].hex()})


@pytest.mark.parametrize('change,why,rc', [
    (lambda d, m: d.path.unlink(), 'no enabled root-owned policy', cli.OK),
    (lambda d, m: d.install(enabled=False), 'no enabled root-owned policy', cli.OK),
    (lambda d, m: d.path.write_text('{'), 'the policy could not be used (JSONDecodeError', cli.CANNOT_TELL),
    (lambda d, m: d.path.chmod(0o666), 'the policy could not be used (ValueError: unqualified', cli.CANNOT_TELL),
    (lambda d, m: m.setattr(de, 'POLICY_OWNER', -1), 'the policy could not be used (ValueError: unqualified',
     cli.CANNOT_TELL),
    (lambda d, m: d.path.write_text(json.dumps({k: v for k, v in json.loads(d.path.read_text()).items()
                                                if k != 'administrator'})), 'does not say that its key', cli.OK),
    (lambda d, m: d.install(administrator='chief'), 'not the administrator now', cli.OK),
    (lambda d, m: d.install(administrator='gone'), 'not the administrator now', cli.OK),
    (lambda d, m: d.install(administrator='nobody'), 'not the administrator now', cli.OK),
    (shared_key, 'also serves other agents', cli.OK),
    (lambda d, m: (gate_verdict.TRUSTED_SIGNERS_PATH.write_text('{')), 'that the agents share could not be read',
     cli.OK),
    (lambda d, m: setattr(d, 'store', SimpleNamespace(graph='urn:g:else', quipu_url='https://graph.example')),
     'another store', cli.CANNOT_TELL),
    (lambda d, m: m.delattr(FilesTracker, 'prove_store'), 'this tracker keeps no signed choices', cli.OK)])
def test_without_a_policy_that_binds_one_key_no_comment_counts(desk, drain, monkeypatch, change, why, rc):  # noqa: F811
    change(desk, monkeypatch)
    for drain.fake.timeline in (RELEASED, []):
        result = desk.write(desk.choose(), dict(author='boss'))
        not_landed(result, 'kind decision) is not released', NO_PROOF, why, BY_HAND)
        assert result.rc == rc and desk.reads == 0
        # Nothing that the line asks for may be a step that cannot help.
        assert 'set the hold label' not in result.out and 'comment on' not in result.out
    (text,) = decisions(drain)
    assert BY_HAND in text


# What a shared result says, and what a job cannot say in it.

def test_the_first_line_says_the_kind_and_the_origin():
    def first(rec):
        return eph.report_text(rec).split('\n')[0]
    assert first(held('decision')).endswith('; launch hold: yes, kind decision')
    assert first(held(None)).endswith('; launch hold: yes')
    assert first(complete()).endswith('; launch hold: no')
    assert first(review('approve')).endswith('; review asked for: yes')
    assert first(review('approve', **SELF)).endswith('; review asked for: no')


@pytest.mark.parametrize('kind', ['maybe', 'review; launch hold: no', 'review extra'])
def test_an_unknown_kind_is_unknown(drain, elsewhere, kind):  # noqa: F811
    drain.fake.branch = f'wt/{WRITER}'
    elsewhere(eph.report_text(held('review')).replace('kind review', f'kind {kind}', 1))
    unknown(drain.run(), 'launch hold')


@pytest.mark.parametrize('forged', ['{head}; review asked for: yes', 'x\r{head}; review asked for: yes'])
def test_a_forged_origin_in_a_summary_releases_nothing(drain, place, forged):  # noqa: F811
    place('own', held('review'))
    rec = review('approve', REVIEWER, **SELF)
    rec['result']['summary'] = forged.format(head=eph.report_head(rec))
    assert '> [ephemeral' in eph.report_text(rec) and eph.report_text(rec).count('\n> ') == ('\r' not in forged)
    record(drain.tracker, rec)
    not_landed(drain.run(), 'kind review) is not released')


def test_a_forged_kind_in_a_summary_changes_nothing(drain, place, monkeypatch):  # noqa: F811
    rec = held('decision')
    rec['result']['summary'] = f'{eph.report_head(rec)}; launch hold: yes, kind review'
    place('other', rec)
    approved(drain.tracker, 'asked', monkeypatch)
    not_landed(drain.run(), 'kind decision) is not released')


# An old record that does not say becomes something to act on, once.

def decisions(drain):  # noqa: F811
    rows = [json.loads(path.read_text()) for path in drain.tracker.root.glob('*.json')]
    return [row['description'] for row in rows if row.get('title', '').startswith('Landing decision:')]


def silent():
    return old(eph.report_text(job(publication=own(), end_publication=dict(state='published', pr=7, head=SHA))))


def test_an_old_record_waits_for_one_named_action_and_then_lands(drain, elsewhere, monkeypatch):  # noqa: F811
    drain.fake.branch = f'wt/{WRITER}'
    elsewhere(silent())
    words = (f'owner/repo#7 at {SHA[:12]}', WRITER, 'does not say whether the launch had a hold',
             'set the hold label once at this head and remove it again')
    for shown in (dict(labels=HELD), dict(labels=[], draft=True)):
        drain.fake.changed.update(shown)
        assert not drain.run().merged and decisions(drain) == []     # somebody still holds it in plain sight
    drain.fake.changed.clear()
    for first in (True, False):
        result = drain.run()
        unknown(result, *words)
        # Filed once, and the next drain does not even look at the board for it.
        assert len(decisions(drain)) == 1 and ('held landing' in result.out) is first
    assert all(word in decisions(drain)[0] for word in words)
    approved(drain.tracker, 'asked', monkeypatch)
    unknown_hold(drain.run(), *words)                         # the review alone does not release it
    # Nothing but the recorded review names this head, so an older removal proves nothing.
    drain.fake.timeline = RELEASED
    unknown_hold(drain.run(), UNPLACED)
    later = time.time() + 60
    drain.fake.timeline = [*RELEASED, label(13, True, later), label(14, False, later + 1)]
    assert drain.run().merged
    assert len(decisions(drain)) == 1


@pytest.mark.parametrize('proven', [True, False])
@pytest.mark.parametrize('shown', [dict(), dict(labels=HELD), dict(draft=True), dict(draft=None)], ids=str)
def test_only_a_head_without_label_and_draft_asks_for_a_decision(shown, proven):
    info = dict(head=dict(ref=f'wt/{WRITER}'), draft=False, labels=[]) | shown
    rec = held(None) if proven else job(publication=own())
    tracker = SimpleNamespace(review_results=lambda *a: None, pull_request_records=lambda *a: Answer.complete_read(
        [dict(kind='run', author=WRITER, item='st-1', at=2.0, text=old(eph.report_text(rec)))], how='test'))
    row = dict(job=REVIEWER, evidence='st-9', verdict='approve', head=SHA, at=1.0, asked=None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(required_review.review_gate, 'recorded', lambda *a: [row] if proven else [])
        patch.setattr(required_review, '_item', lambda *a: '')
        state, why = required_review.state(
            dict(forge='forgejo', repo='owner/repo', pr=7, head=SHA, item=None), info, git=None, mode=lambda: '',
            records=list, tracker=lambda: tracker, api=lambda: lambda path: [], role_of=None)
    assert state == (required_review.HELD if proven else required_review.UNKNOWN), why
    assert why.person is (shown == {}), why


def test_an_old_record_that_was_released_waits_only_for_its_review(drain, elsewhere, monkeypatch):  # noqa: F811
    drain.fake.branch = f'wt/{WRITER}'
    elsewhere(silent())
    drain.fake.timeline = [push(3, SHA, 500), *RELEASED]
    result = drain.run()
    unknown(result)
    assert 'set the hold label' not in result.out and len(decisions(drain)) == 1


def test_the_full_record_on_this_host_answers_for_an_old_shared_result(drain, elsewhere, monkeypatch):  # noqa: F811
    drain.fake.branch = f'wt/{WRITER}'
    elsewhere(silent())
    eph.write(drain.root, job(publication=own()))
    approved(drain.tracker, None, monkeypatch)
    assert drain.run().merged


def test_a_branch_without_any_record_can_be_released(drain, monkeypatch):  # noqa: F811
    drain.fake.branch = f'wt/{WRITER}'
    drain.run()
    assert decisions(drain) == []                             # the record can still arrive
    approved(drain.tracker, 'asked', monkeypatch)
    unknown_hold(drain.run(), f'no record of job {WRITER}')
    assert len(decisions(drain)) == 1
    drain.fake.timeline = [push(3, SHA, 500), *RELEASED]
    assert drain.run().merged


def test_a_held_decision_is_filed_with_its_reason_and_a_preview_files_nothing(drain, place, monkeypatch):  # noqa: F811
    place('own', held('decision'))
    approved(drain.tracker, 'asked', monkeypatch)
    drain.run('--dry-run')
    assert decisions(drain) == []
    drain.run()
    (text,) = decisions(drain)
    assert 'kind decision) is not released' in text and BY_HAND in text and f'Head: {SHA}' in text
    assert 'It will not be retried' not in text


@pytest.mark.parametrize('by_hand', [False, True], ids=['own item', 'ask by hand'])
def test_a_held_head_that_is_refused_for_good_gets_a_second_item(drain, place, monkeypatch, by_hand):  # noqa: F811
    """The refusal once stayed in the ledger, and the old item, even closed, still promised a landing."""
    place('own', held('order'))
    approved(drain.tracker, 'asked', monkeypatch)
    if by_hand:
        drain.tracker.create('ASK operator: owner/repo #7', labels='needs-operator', description=f'head {SHA}')
    drain.run()
    held_item = next(r['detail'] for r in pe._ledger(drain.root) if r['outcome'] == landing_handoff.HELD_HANDED_OFF)
    assert len(decisions(drain)) == (0 if by_hand else 1)
    drain.tracker.update(held_item, status='closed')
    before = decisions(drain)
    drain.fake.timeline, drain.fake.tier = RELEASED, 3
    for _ in range(2):                                        # one item, and no second one at the next drain
        result = drain.run()
        assert not result.merged and result.settled['outcome'] == pe.LANDING_REFUSED
        (text,) = [row for row in decisions(drain) if row not in before]
        assert 'ended with a refusal. It will not be retried' in text and 'tier 3' in text
        assert f'This replaces {held_item}, which says that a later drain can land this head' in text
    assert by_hand or 'If it is refused for good, a second item says so.' in before[0]


def test_a_github_arm_that_only_a_decision_ends_is_filed_too(store, tmp_path, monkeypatch, capsys):  # noqa: F811
    from test_pr_auto_merge import no_open_prs
    root, _, launched = store
    FilesTracker(root / 'items').create('the work item')
    fake = Pull()
    eph.write(root, dict(held('decision', repo='o/n', item='st-1', forge='github'), publication=dict(
        repo='o/n', pr=7, branch=BRANCH, head=HEAD, verified=True, hold_policy=dict(sources=['decision'])),
        end_publication={}))
    signed(monkeypatch, {'approved': True, 'blocking': []})
    arm = cli._spawn_auto_merge
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a, **k: arm(
        *a, gh=fake.gh, run=fake.run, quipu=object(), review_reader=lambda *a, **k: [{'mode': 'none'}], **k))
    monkeypatch.setattr(cli, '_gh_json', lambda path: fake.gh(path) if path.endswith('/pulls/7') else no_open_prs(path))
    monkeypatch.setattr(cli, '_drain_event_pr_stale', lambda e, **kw: '')
    event = dict(event_id=pe.event_id('o/n', 7, HEAD, 'auto-merge'), repo='o/n', pr=7, head=HEAD,
                 job='auto-merge', item='st-1', reason='review-satisfied')
    path = tmp_path / 'events.jsonl'
    path.write_text(json.dumps(event) + '\n')
    world = SimpleNamespace(tracker=FilesTracker(root / 'items'))
    for _ in range(2):
        _st(root, '--drain-events', str(path))
        out = capsys.readouterr().out
        assert 'held ' in out and 'kind decision) is not released' in out, out
        assert len(decisions(world)) == 1 and event['event_id'] not in pe.settled(root)
    assert fake.node['autoMergeRequest'] is None and not launched


def test_nothing_says_who_removed_a_label(drain, place, monkeypatch):  # noqa: F811
    place('own', held('order'))
    approved(drain.tracker, 'asked', monkeypatch)
    for rows in (SHOWN['lost'], [label(1, True, 0), label(2, False, 1)], [push(3, OLD, 500), *RELEASED]):
        drain.fake.timeline = [dict(row, user=dict(login='the-shared-login')) for row in rows]
        out = drain.run().out
        assert 'is not released' in out and 'the-shared-login' not in out
        assert not re.search(r'(removed|lifted|set) by|(person|lead|administrator|operator) (has )?(removed|lifted)', out)
    (text,) = decisions(drain)
    assert 'the-shared-login' not in text and 'removed by' not in text
    assert 'not who did it' in (Path(__file__).parents[1] / 'docs' / 'ephemeral-agents.md').read_text()


# st's own review label. Its removal must not read as the release of another hold.

def refusal(github, **over):
    """A review refuses the head: st sets the label, which was lost before."""
    rec = dict(name='eph-review-fff666', job='review', repo='o/n', pr=7, head=HEAD, forge='github', **over)
    f = github.fake
    _notes, problem = cli._spawn_request_changes(rec, HEAD, '1. a bug', gh=f.gh, run=f.run, root=github.root)
    assert not problem and f.info['labels'] == HELD
    f.reviews.clear()                                         # dismissed by the approve


def approve_after(github, late=lambda: None, **over):
    """The two steps of an approve that somebody asked for: st's own label, then the landing."""
    f = github.fake
    rec = dict(name=APPROVER, job='review', repo='o/n', pr=7, head=HEAD, forge='github', **over)
    late()
    notes, problem = cli._spawn_release_own_hold(a_for(github.root), rec, HEAD, gh=f.gh, run=f.run)
    return SimpleNamespace(said=' '.join([*notes, problem]), landing=github.go(True),
                           held=f.info['labels'] == HELD, removed=('remove', None) in f.label_writes)


DETAILS['window'] = dict(kind='window', reason='waits for its window', until='2099-01-01')


@HOSTS
@pytest.mark.parametrize('kind', ['order', 'window', 'decision', None])
def test_sts_own_label_stays_while_another_hold_stands(github, monkeypatch, kind, host):
    github.put(host, held(kind))
    refusal(github)
    result = approve_after(github)
    assert result.held and not result.removed and not result.landing.armed, result
    assert f'another hold needs the hold label. o/n#7 at {HEAD[:12]}: the hold of job {WRITER}' in result.said
    assert (f'kind {kind}' if kind else 'its kind is not stated') in result.said
    assert (BY_HAND if kind == 'decision' else 'remove the hold label at this head once') in result.said
    # Nor does a later event find a release in the history.
    approved(github.tracker, 'asked', monkeypatch, repo='o/n', head=HEAD, forge='github')
    assert not github.go(False).armed
    if kind != 'decision':                                    # a person ends it, and the head lands
        github.fake.info['labels'] = []
        github.fake.label_event('unlabeled', 'hold')
        assert github.go(False).armed


def unread_ledger(github, monkeypatch):
    github.put('own', held('order'))
    eph.record_path(github.root, WRITER).write_text('{')


def unread_tracker(github, monkeypatch):
    monkeypatch.setattr(FilesTracker, 'pull_request_records', lambda *a: (_ for _ in ()).throw(OSError('board')),
                        raising=False)


def broken_result(github, monkeypatch):
    rec = held('order')
    github.put('other', rec)
    row = dict(kind='run', author=WRITER, item=github.item, at=2.0, text=eph.report_text(rec).replace('{', '{{'))
    monkeypatch.setattr(FilesTracker, 'pull_request_records', lambda *a: Answer.complete_read([row], how='test'),
                        raising=False)


@pytest.mark.parametrize('broken,why', [
    (lambda g, m: None, f'no record of job {WRITER}'), (unread_ledger, 'job ledger unreadable'),
    (unread_tracker, 'OSError: board'), (broken_result, 'broken')],
    ids=['unknown', 'ledger', 'tracker', 'shared'])
def test_sts_own_label_stays_while_a_record_is_unknown(github, monkeypatch, broken, why):
    broken(github, monkeypatch)
    refusal(github)
    result = approve_after(github)
    assert result.held and not result.removed and not result.landing.armed
    assert 'another hold needs the hold label' in result.said and why in result.said


@HOSTS
@pytest.mark.parametrize('rec', [held('review'), complete()], ids=['review hold', 'no hold'])
def test_sts_own_label_goes_as_before_when_nothing_else_stands(github, rec, host):
    github.put(host, rec)
    refusal(github)
    result = approve_after(github)
    assert result.removed and not result.held and result.landing.armed, result
    assert 'removed the hold label st set' in result.said
    assert [(e['event'], bool(e['created_at'])) for e in github.fake.events] == [('labeled', True), ('unlabeled', True)]


def test_sts_own_label_goes_on_the_branch_of_a_person(github):
    github.fake.info['head']['ref'] = 'topic'
    refusal(github)
    result = approve_after(github)
    assert result.removed and result.landing.armed


def test_a_label_that_changes_during_the_question_is_not_removed(github, monkeypatch):
    """Somebody takes st's label away and sets their own while the records are read."""
    github.put('own', complete())
    refusal(github)
    f, ask = github.fake, cli._spawn_other_holds

    def slow(*args, **kw):
        question = ask(*args, **kw)

        def once(info):
            f.label_event('unlabeled', 'hold')
            f.label_event('labeled', 'hold')
            return question(info)
        return once
    monkeypatch.setattr(cli, '_spawn_other_holds', slow)
    result = approve_after(github)
    assert result.held and not result.removed and "not st's to remove" in result.said


@pytest.mark.parametrize('fault', ['hold', 'unread', 'reply lost'])
def test_a_hold_that_comes_during_the_removal_gets_the_label_back(github, fault):
    """The forge has no conditional removal, so the question is asked once more after it."""
    github.put('own', complete())
    refusal(github)
    f, run, gh, after = github.fake, github.fake.run, github.fake.gh, []

    def remove(argv, **kw):
        done = run(argv, **kw)
        if 'DELETE' in argv:
            after.append(argv)
            if fault != 'unread':
                # Older than the removal, so the history alone would read as its release.
                github.put('own', held('order'))
        return CompletedProcess(argv, 1, '', 'lost') if 'DELETE' in argv and fault == 'reply lost' else done

    def read(path):
        if fault == 'unread' and len(after) == 1 and path.endswith('/pulls/7'):
            after.append(path)
            raise OSError('forge')
        return gh(path)
    f.run, f.gh = remove, read
    result = approve_after(github)
    assert result.removed and result.held and not result.landing.armed
    assert 'not proved free of another hold' in result.said and 'the hold label is on the PR again' in result.said
    assert ('kind order' if fault != 'unread' else 'OSError: forge') in result.said


def test_two_approves_at_once_wait_for_each_other(github, monkeypatch):
    github.put('own', complete())
    refusal(github)
    real, second = review_hold._release_lock, []

    def lock(*args):
        if not second:                                        # the other one is through before this one gets in
            second.append(None)
            second[0] = approve_after(github)
        return real(*args)
    monkeypatch.setattr(review_hold, '_release_lock', lock)
    assert approve_after(github).said.strip() == '' and second[0].removed
    assert github.fake.label_writes.count(('remove', None)) == 1


@pytest.mark.parametrize('when', ['before', 'during'])
def test_the_release_of_a_held_draft_asks_again_too(tmp_path, when):
    from test_review_release import JOB, DraftForge, author
    f, asked = DraftForge(), []
    author(tmp_path)

    def stands(info):
        asked.append([row['name'] for row in info['labels']])
        late = 'unhold' in f.steps
        return 'the hold of job x (kind order) is not released' if late is (when == 'during') else ''
    release = review_hold.ReviewRelease(tmp_path, JOB, HEAD, gh=f.gh, run=f.run, approved=True, stands=stands)
    with pytest.raises(eph.Refused, match='kind order'):
        release.perform()
    assert 'hold' in f.names and ('unhold' in f.steps) is (when == 'during')
    assert all('hold' in names for names in asked)            # asked as the PR was before the removal
