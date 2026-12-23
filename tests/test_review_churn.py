"""Offline producer actions through the actual PR drain and file inbox."""
from forge_fixtures import GITHUB, FORGEJO
import hashlib
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, pr_events as pe
from shantytown.inbox import FilesInbox
from test_ephemeral import _st, store  # noqa: F401


EARLY = "2026-12-18T14:00:00Z"
LATER = "2026-12-18T14:01:00Z"


def action(forge="github"):
    identity = "forgejo:o/n" if forge == FORGEJO else "o/n"
    return dict(event_id=hashlib.sha256(f"{identity}|7||lead".encode()).hexdigest(),
                repo="o/n", pr=7, head="a" * 40, job="lead", item=None,
                reason="review-churn", observed_at="2026-12-18T14:00:00Z",
                lane="product", lead="lea", change_rounds=3, trusted_comments=0,
                held=False, changes_requested=False,
                task="Diagnose the repeated reviews or comments and coordinate correction. "
                     "Respect holds and vetoes. Do not request another review or merge.",
                **({"forge": forge} if forge != GITHUB else {}))


@pytest.mark.parametrize("bad", [
    dict(job="task"), dict(reason="ci-red"), dict(task="merge"), dict(to="boss"),
    dict(forge="forgejo"), dict(forge="unknown"), dict(pr=True), dict(head="a"),
    dict(change_rounds=2), dict(trusted_comments=True), dict(held=1), dict(changes_requested=None),
    dict(lane=".."), dict(lead="-x"), dict(observed_at="yesterday"), dict(item=[]),
    dict(event_id=pe.event_id("o/n", 7, "a" * 40, "lead")),
])
def test_wire(bad):
    with pytest.raises(ValueError):
        pe.parse(json.dumps(action() | bad))


@pytest.fixture
def scenario(store, tmp_path, monkeypatch):
    root, panes, launched = store
    (root / "crew/lea.json").write_text(json.dumps(dict(role="lead", reports_to="boss")))
    cfg = dict(repo_lanes={"o/n": "product"}, lane_leads={"product": "lea"},
               trusted_logins=["author", "reviewer", "Judge"], verdict_logins=["judge"],
               churn_bot_logins=["checks[bot]"])
    monkeypatch.setenv("SHANTY_REVIEW_CHURN", json.dumps(dict(github=cfg, forgejo=cfg)))
    inbox = FilesInbox(root / "inbox")
    monkeypatch.setattr(cli, "_inbox", lambda *args, **kw: inbox)
    repo = dict(full_name="o/n")
    head = "b" * 40
    info = dict(number=7, state="open", merged=False, draft=False, user=dict(login="author"),
                labels=[dict(name="hold")], head=dict(repo=repo, ref="wt/boss", sha=head),
                base=dict(repo=repo), body="lead: boss")
    reviews = [dict(id=i, state="CHANGES_REQUESTED", commit_id=str(i) * 40,
                    user=dict(login="reviewer"), dismissed=False, submitted_at="2026-12-18T14:00:00Z") for i in range(1, 4)]
    comments = []
    queue = dict(headRefOid=head, isInMergeQueue=False)
    calls = []

    def api(path, *args):
        calls.append(path)
        if path == "graphql":
            return dict(data=dict(repository=dict(pullRequest=queue)))
        if path == "repos/o/n/pulls/7":
            return info.copy()
        if path.startswith("repos/o/n/pulls/7/reviews"):
            return [] if path.endswith("&page=2") and "per_page=50" in path else reviews
        if path.startswith("repos/o/n/issues/7/comments"):
            if "per_page=100" in path:
                start = (int(path.split("&page=")[1]) - 1) * 100
                return comments[start:start + 100]
            return comments
        pytest.fail(f"unexpected request {path}")

    monkeypatch.setattr(cli, "_lifecycle_api", lambda ev: api)

    def run(*events, dry=False):
        path = tmp_path / "stream"
        path.write_text("\n".join(map(json.dumps, events)))
        result = _st(root, "--drain-events", str(path), *(["-n"] if dry else []))
        assert not launched
        return result

    return SimpleNamespace(**locals())


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_one_notice_even_across_pushes(scenario, forge):
    s = scenario
    ev = action(forge)
    if forge == FORGEJO:
        for row in s.reviews:
            row["state"] = "REQUEST_CHANGES"
    with pytest.raises(ValueError):
        pe.argv(pe.parse(json.dumps(ev)))
    assert s.run(ev, dry=True) == cli.OK
    assert not s.inbox.unread("lea")
    assert s.run(ev, ev) == cli.OK
    s.calls.clear()
    assert s.run(dict(ev, head="c"*40)) == cli.OK
    assert not s.calls
    msg, = s.inbox.unread("lea")
    assert s.head in msg.body and "Held=True" in msg.body and "Outstanding change request=True" in msg.body
    assert "boss" not in msg.body and not s.inbox.unread("boss")


@pytest.mark.parametrize("case", ["closed", "merged", "draft", "queued", "moved", "lane", "lead",
                                  "fork", "duplicate", "labels", "truncated", "self", "actor", "bot"])
def test_no_notice(scenario, case):
    s = scenario
    ev = action()
    if case == "closed":
        s.info["state"] = "closed"
    elif case in ("merged", "draft"):
        s.info[case] = True
    elif case == "queued":
        s.queue.update(isInMergeQueue=True, mergeQueueEntry=dict(state="QUEUED"))
    elif case == "moved":
        s.queue["headRefOid"] = "c"*40
    elif case in ("lane", "lead"):
        ev[case] = "boss"
    elif case == "fork":
        s.info["head"]["repo"] = dict(full_name="fork/n")
    elif case == "duplicate":
        s.reviews[2] = s.reviews[0]
    elif case == "labels":
        del s.info["labels"]
    elif case == "truncated":
        s.reviews.extend([s.reviews[0]] * 97)
    elif case == "self":
        s.reviews[0]["user"]["login"] = "author"
    elif case == "actor":
        s.panes.verified_actor = None
    elif case == "bot":
        s.info["user"]["login"] = "checks[bot]"
    result = s.run(ev)
    assert result == (cli.OK if case in ("closed", "merged", "draft", "queued", "duplicate", "self")
                      else cli.CANNOT_TELL)
    assert not list(s.inbox.root.glob("msg-*"))


@pytest.mark.parametrize("verdict", [True, False])
def test_comment_threshold(scenario, verdict):
    s = scenario
    s.reviews.clear()
    s.comments.extend(dict(id=i, user=dict(login="judge" if verdict else "checks[bot]"),
                           author_association="NONE", created_at=EARLY, updated_at=EARLY,
                           body="REQUEST CHANGES at head " + s.head)
                      for i in range(1, 4 if verdict else 7))
    assert s.run(action()) == cli.OK
    msg, = s.inbox.unread("lea")
    assert ("3 change requests" if verdict else "0 change requests, 6 trusted comments") in msg.body


@pytest.mark.parametrize("error", [PermissionError, TimeoutError])
def test_uncertain_delivery_never_retried(scenario, monkeypatch, error, capsys):
    s = scenario
    attempts = []

    def fail(*args, **kw):
        attempts.append(args)
        raise error()

    monkeypatch.setattr(s.inbox, "deliver_once", fail)
    for _ in range(2):
        assert s.run(action()) == cli.CANNOT_TELL
        assert ("refused" if error is PermissionError else "unknown") in capsys.readouterr().err
    assert len(attempts) == 1


def test_ambiguous_destination():
    with pytest.raises(ValueError, match="duplicate"):
        pe.parse('{"lead":"boss",' + json.dumps(action())[1:])


@pytest.mark.parametrize("current", [True, False])
def test_later_approval_preserves_churn(scenario, current):
    s = scenario
    s.reviews.append(dict(id=4, user=dict(login="reviewer"), state="APPROVED",
                          submitted_at="2026-12-18T14:01:00Z",
                          commit_id=s.head if current else "a" * 40))
    assert s.run(action()) == cli.OK
    msg, = s.inbox.unread("lea")
    assert f"Outstanding change request={not current}" in msg.body
    assert "3 change requests" in msg.body


def test_both_forges_are_independent(discussion):
    s = discussion
    assert s.run(action(), action("forgejo")) == cli.OK
    assert len(s.inbox.unread("lea")) == 2


def test_crash_after_intent(scenario):
    s = scenario
    ev = action()
    parent = pe.ledger_path(s.root).parent
    parent.mkdir(parents=True, exist_ok=True)
    (parent / ("review-churn-" + ev["event_id"])).touch()
    assert s.run(ev) == cli.CANNOT_TELL
    assert not s.inbox.unread("lea")


@pytest.fixture
def discussion(scenario):
    s = scenario
    s.reviews.clear()
    s.comments.extend(dict(id=i, user=dict(login="reviewer"), body="Please clarify")
                      for i in range(1, 7))
    return s


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("login,count,veto", [
    ("outsider", 6, False), ("checks[bot]", 7, False),
    ("reviewer", 7, False), ("judge", 7, True),
])
def test_comment_verdict_authority(discussion, forge, login, count, veto):
    s = discussion
    s.comments.append(dict(id=7, user=dict(login=login), author_association="NONE",
                           created_at=EARLY, updated_at=EARLY,
                           body="REQUEST CHANGES at head " + s.head))
    assert s.run(action(forge)) == cli.OK
    msg, = s.inbox.unread("lea")
    assert f"{int(veto)} change requests, {count} trusted comments" in msg.body
    assert f"Outstanding change request={veto}" in msg.body


@pytest.mark.parametrize("forge,valid,other", [
    ("github", "CHANGES_REQUESTED", "REQUEST_CHANGES"),
    ("forgejo", "REQUEST_CHANGES", "CHANGES_REQUESTED"),
])
@pytest.mark.parametrize("state", ["UNKNOWN", "other-forge", " ", None, []])
def test_bad_review_preserves_notice(discussion, forge, valid, other, state):
    s = discussion
    ev = action(forge)
    s.reviews.append(dict(id=1, user=dict(login="reviewer"), dismissed=False,
                          state=other if state == "other-forge" else state,
                          commit_id=s.head, submitted_at="2026-12-18T14:00:00Z"))
    assert s.run(ev) == cli.CANNOT_TELL
    assert not s.inbox.unread("lea")
    assert not (pe.ledger_path(s.root).parent / ("review-churn-" + ev["event_id"])).exists()
    s.reviews[0]["state"] = valid
    assert s.run(ev, ev) == cli.OK
    msg, = s.inbox.unread("lea")
    assert "Outstanding change request=True" in msg.body


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_verdict_after_first_hundred_comments(discussion, forge):
    s = discussion
    s.comments.extend(dict(id=i, user=dict(login="outsider"), author_association="NONE",
                           body="question") for i in range(7, 101))
    s.comments.append(dict(id=101, user=dict(login="judge"), created_at=EARLY, updated_at=EARLY,
                           body="REQUEST CHANGES at head " + s.head))
    assert s.run(action(forge)) == cli.OK
    msg, = s.inbox.unread("lea")
    assert "1 change requests, 7 trusted comments" in msg.body
    assert "Outstanding change request=True" in msg.body


def assert_unclaimed(s, ev):
    assert s.run(ev) == cli.CANNOT_TELL
    assert not s.inbox.unread("lea")
    assert not (pe.ledger_path(s.root).parent / ("review-churn-" + ev["event_id"])).exists()


@pytest.mark.parametrize("association", [pytest.param(..., id="missing"), None, "", " ", "UNKNOWN", 1, "NONE"])
def test_approval_association(discussion, association):
    s = discussion
    ev = action()
    approval = dict(id=2, user=dict(login="new-reviewer"), state="APPROVED",
                    submitted_at="2026-12-18T14:01:00Z", commit_id=s.head)
    if association is not ...:
        approval["author_association"] = association
    s.reviews.extend([dict(id=1, user=dict(login="reviewer"), state="CHANGES_REQUESTED",
                           submitted_at="2026-12-18T14:00:00Z", commit_id=s.head), approval])
    if association != "NONE":
        assert_unclaimed(s, ev)
        approval["author_association"] = "MEMBER"
    assert s.run(ev, ev) == cli.OK
    msg, = s.inbox.unread("lea")
    assert f"Outstanding change request={association == 'NONE'}" in msg.body


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("ref", [pytest.param(..., id="missing"), None, 1, "", "   "])
def test_incomplete_branch(discussion, forge, ref):
    s = discussion
    ev = action(forge)
    head = s.info["head"]
    if ref is ...:
        del head["ref"]
    else:
        head["ref"] = ref
    assert_unclaimed(s, ev)
    head["ref"] = "wt/fixed"
    assert s.run(ev, ev) == cli.OK
    assert len(s.inbox.unread("lea")) == 1


def test_author_loses_trust_during_read(discussion, monkeypatch):
    s = discussion
    s.info.update(user=dict(login="new-author"), author_association="MEMBER")

    def api(path, *args):
        result = s.api(path, *args)
        if path == "repos/o/n/pulls/7" and s.calls.count(path) == 2:
            result["author_association"] = "NONE"
        return result

    monkeypatch.setattr(cli, "_lifecycle_api", lambda ev: api)
    assert_unclaimed(s, action())


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_explicit_comment_bot_needs_no_association(discussion, forge):
    s = discussion
    s.comments[0]["user"]["login"] = "checks[bot]"
    assert s.run(action(forge)) == cli.OK
    assert len(s.inbox.unread("lea")) == 1


@pytest.mark.parametrize("forge,source", [
    ("github", "comment"), ("github", "review"), ("forgejo", "review"),
])
@pytest.mark.parametrize("author,stamp,current,veto", [
    ("judge", LATER, True, True), ("Judge", LATER, True, True),
    ("author", EARLY, True, True), ("author", LATER, False, True),
    ("author", LATER, True, False),
])
def test_independent_approval(discussion, forge, source, author, stamp, current, veto):
    s = discussion
    s.info["user"]["login"] = author
    s.reviews.append(dict(id=1, user=dict(login="reviewer"), dismissed=False,
                          state="CHANGES_REQUESTED" if forge == GITHUB else "REQUEST_CHANGES",
                          commit_id="a" * 40, submitted_at=EARLY))
    commit = s.head if current else "a" * 40
    if source == "comment":
        s.comments.append(dict(id=7, user=dict(login="judge"), created_at=stamp,
                               updated_at=stamp, body="APPROVE at head " + commit))
    else:
        s.reviews.append(dict(id=2, user=dict(login="judge"), dismissed=False,
                              state="APPROVED", submitted_at=stamp, commit_id=commit))
    assert s.run(action(forge)) == cli.OK
    msg, = s.inbox.unread("lea")
    assert f"Outstanding change request={veto}" in msg.body


@pytest.mark.parametrize("forge,word", [
    ("github", "REQUEST CHANGES"), ("forgejo", "REQUEST CHANGES"), ("github", "APPROVE"),
])
@pytest.mark.parametrize("field,value", [
    ("updated_at", "2026-12-18T14:02:00Z"), ("updated_at", None),
    ("updated_at", "bad"), ("created_at", "bad"), ("created_at", None),
    ("updated_at", "2026-12-18T14:00:00.0000001Z"), ("created_at", "0001-01-01T00:00:00+01:00"),
    ("updated_at", "2026-12-18T14:00:00"), ("created_at", "2026-12-18T14:00:00"),
])
def test_ambiguous_comment_time_retries(discussion, forge, word, field, value):
    s = discussion
    ev = action(forge)
    changes = word == "REQUEST CHANGES"
    s.reviews.append(dict(id=1, user=dict(login="reviewer"), dismissed=False,
                          state="APPROVED" if changes else "CHANGES_REQUESTED",
                          commit_id=s.head, submitted_at=LATER if changes else EARLY))
    comment = dict(id=7, user=dict(login="judge"), body=word + " at head " + s.head,
                   created_at=EARLY, updated_at=EARLY)
    s.comments.append(comment)
    if value is None:
        del comment[field]
    else:
        comment[field] = value
    assert_unclaimed(s, ev)
    comment.update(created_at=LATER, updated_at="2026-12-18T15:01:00+01:00")
    assert s.run(ev, ev) == cli.OK
    msg, = s.inbox.unread("lea")
    assert f"Outstanding change request={changes}" in msg.body
