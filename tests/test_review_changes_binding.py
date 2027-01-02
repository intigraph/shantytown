"""A REQUEST CHANGES verdict binds on the forge, and nothing else arms over it.

The scenario these tests replay: a review job requested changes as a comment
and a signed record only, the authoring task job then armed auto-merge on its
own PR with the shared token, and GitHub merged it because branch protection
saw no blocking review. Each check below is shown refusing, and each refusal
has a control that shows the same fixture still arms or posts when it should.
"""
from forge_fixtures import GITHUB
import json
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from test_ephemeral import store  # noqa: F401
from test_pr_auto_merge import HEAD, Forge

from shantytown import actor_identity, cli, ephemeral as eph

OLD = "b" * 40
JOB = dict(name="eph-review-abc123", job="review", repo="o/n", pr=7, head=HEAD)


class ReviewForge(Forge):
    """Forge plus the review write and read-back endpoints."""

    def __init__(self):
        super().__init__()
        self.node["autoMergeRequest"] = {"enabledAt": "armed-by-the-author"}
        self.posted, self.dismissed, self.disarms = [], [], []
        self.post_reply = None  # None: GitHub accepts the review
        self.events, self.label_writes = [], []
        self.login = "operator"  # the account st's gh credentials act as

    def gh(self, path):
        if path == "user":
            return {"login": self.login}
        if path.startswith("repos/o/n/issues/7/events?per_page=100&page="):
            page = int(path.rsplit("=", 1)[1])
            return self.events[(page - 1) * 100:page * 100]
        prefix = "repos/o/n/pulls/7/reviews/"
        if path.startswith(prefix):
            rid = int(path[len(prefix):])
            return next(r for r in self.reviews if r["id"] == rid)
        return super().gh(path)

    def run(self, argv, **kw):
        if argv[:2] == ["gh", "api"] and "-X" in argv:
            method, path = argv[argv.index("-X") + 1], argv[argv.index("-X") + 2]
            payload = json.loads(kw.get("input") or "null")
            if method == "DELETE" and path == "repos/o/n/issues/7/labels/hold":
                self.label_writes.append(("remove", None))
                self.info["labels"] = [x for x in self.info["labels"] if x["name"] != "hold"]
                return CompletedProcess(argv, 0, json.dumps(self.info["labels"]), "")
            if method == "POST" and path == "repos/o/n/pulls/7/reviews":
                self.posted.append(payload)
                if self.post_reply is not None:
                    return CompletedProcess(argv, 1, "", self.post_reply)
                review = dict(id=100 + len(self.reviews), state="CHANGES_REQUESTED",
                              commit_id=payload["commit_id"], body=payload["body"],
                              user={"login": "operator"}, submitted_at="2026-12-16T17:20:00Z")
                self.reviews.append(review)
                return CompletedProcess(argv, 0, json.dumps(review), "")
            if method == "POST" and path == "repos/o/n/issues/7/labels":
                self.label_writes.append(("add", payload))
                for name in payload["labels"]:
                    if name not in {x["name"] for x in self.info["labels"]}:
                        self.info["labels"].append({"name": name})
                        self.events.append({"id": 900 + len(self.events), "event": "labeled",
                                            "label": {"name": name},
                                            "actor": {"login": self.login}})
                return CompletedProcess(argv, 0, json.dumps(self.info["labels"]), "")
            if method == "PUT" and path.endswith("/dismissals"):
                rid = int(path.split("/")[-2])
                self.dismissed.append(rid)
                self.dismissal = payload
                review = next(r for r in self.reviews if r["id"] == rid)
                review["state"] = "DISMISSED"
                return CompletedProcess(argv, 0, json.dumps(review), "")
            raise AssertionError(argv)
        if "--disable-auto" in argv:
            self.disarms.append(argv)
            self.node["autoMergeRequest"] = None
            return CompletedProcess(argv, 0, "", "")
        return super().run(argv, **kw)


@pytest.fixture(autouse=True)
def no_identity_service(monkeypatch):
    monkeypatch.setattr(actor_identity, "authenticated_actor", lambda **kw: None)


def a_for(tmp_path):
    return SimpleNamespace(root=tmp_path, dry_run=False)


def arm(tmp_path, f, *, review_job=None, verdict=None):
    return cli._spawn_auto_merge(a_for(tmp_path), "o/n", 7, HEAD, gh=f.gh, run=f.run,
                                 review_job=review_job, quipu=object(),
                                 review_reader=lambda *a, **k: [{"mode": "non-author"}])


def signed(monkeypatch, *states):
    """Successive fresh reads of the signed verdicts, last one repeating."""
    reads = list(states)
    monkeypatch.setattr(cli, "_spawn_verdict_approval",
                        lambda *a, **k: reads.pop(0) if len(reads) > 1 else reads[0])
    monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (
        SimpleNamespace(verdict_graph="urn:test:reviews"), None))


# --- 1. a changes verdict posts a blocking review and disarms ------------------

def test_changes_verdict_posts_a_real_review_and_disarms_with_read_back(tmp_path):
    f = ReviewForge()
    notes, problem = cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=f.gh, run=f.run,
                                                root=tmp_path)
    assert problem == ""
    (payload,) = f.posted
    assert payload["event"] == "REQUEST_CHANGES" and payload["commit_id"] == HEAD
    assert payload["body"].startswith(cli._CHANGES_REVIEW_MARK) and "1. a bug" in payload["body"]
    assert any("read back" in n for n in notes)
    assert len(f.disarms) == 1 and f.node["autoMergeRequest"] is None
    assert any("disarmed" in n for n in notes)


def test_same_account_skips_only_review_and_reports_merge_controls(tmp_path):
    f = ReviewForge()
    f.info["user"]["login"] = f.login.upper()
    notes, problem = cli._spawn_request_changes(JOB, HEAD, "a bug", gh=f.gh, run=f.run,
                                                root=tmp_path)
    assert problem == "" and not f.posted
    (note,) = [n for n in notes if "same account" in n]
    assert "no binding review" in note and "hold and disarm" in note
    assert any("hold:" in n and "read back" in n for n in notes)
    assert any("disarmed" in n and "read back" in n for n in notes)
    assert f.node["autoMergeRequest"] is None


@pytest.mark.parametrize("identity", ["different", "missing-author", "missing-login",
                                      "blank", "malformed", "unavailable"])
def test_other_or_unknown_identity_reports_review_refusal_and_disarms(identity):
    f = ReviewForge()
    if identity == "missing-author":
        del f.info["user"]
    elif identity == "missing-login":
        f.login = None
    elif identity == "blank":
        f.info["user"]["login"] = f.login = " "
    elif identity == "malformed":
        f.info["user"]["login"] = f.login = 1

    def gh(path):
        if identity == "unavailable" and path == "user":
            raise TimeoutError
        return f.gh(path)

    f.post_reply = "HTTP 422: Unprocessable Entity"
    notes, problem = cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=gh, run=f.run)
    assert len(f.posted) == 1
    assert "REQUEST_CHANGES review NOT posted" in problem and "422" in problem
    assert len(f.disarms) == 1 and f.node["autoMergeRequest"] is None
    assert any("disarmed" in n for n in notes)


@pytest.mark.parametrize("same_account", [False, True])
def test_a_disarm_that_does_not_read_back_is_a_problem_not_a_success(same_account):
    f = ReviewForge()
    if same_account:
        f.login = f.info["user"]["login"]
    real = f.run
    def stuck(argv, **kw):
        if "--disable-auto" in argv:
            return CompletedProcess(argv, 0, "", "")  # exit 0, still armed
        return real(argv, **kw)
    notes, problem = cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=f.gh, run=stuck)
    assert "disarm unproved" in problem
    assert not any("disarmed" in n for n in notes)


@pytest.mark.parametrize("failure", ["same-account", "422", "exception", "comment", "graphql",
                                     "moved", "missing", "stuck", "merged"])
def test_report_with_refused_review_withdraws_queue_and_auto(store, monkeypatch, failure):
    from test_ephemeral import _attended_review, _st
    root, rec = _attended_review(store, monkeypatch)

    def comment(*args):
        if failure == "comment":
            raise RuntimeError("comment transport")
        return "", "comment posted"

    monkeypatch.setattr(cli, "_spawn_post_review_comment", comment)
    monkeypatch.setattr(cli, "_spawn_write_verdict", lambda *a: ("signed changes", ""))
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k: pytest.fail("changes never arms"))
    f = ReviewForge()
    f.info.update(number=3)
    same = failure == "same-account"
    if same:
        f.info.update(user={"login": f.login}, labels=[{"name": "hold"}])
    f.node.update(number=3, isInMergeQueue=True, mergeQueueEntry={"id": "MQ_1"})
    events = []

    def gh(path):
        if path == "user":
            return f.gh(path)
        assert path == "repos/o/n/pulls/3"
        return f.info

    import subprocess
    original_run = subprocess.run

    def run(argv, **kw):
        if argv[0] != "gh":
            return original_run(argv, **kw)
        if "POST" in argv:
            assert "repos/o/n/pulls/3/reviews" in argv
            assert json.loads(kw["input"])["commit_id"] == HEAD
            events.append("review")
            if failure == "exception":
                raise RuntimeError("review transport")
            return CompletedProcess(argv, 1, "", "HTTP 422")
        if any(arg.startswith("query=mutation") for arg in argv):
            assert argv == ["gh", "api", "graphql", "-f",
                            "query=mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}",
                            "-f", "id=PR_1"]
            events.append("dequeue")
            if failure != "stuck":
                f.node.update(isInMergeQueue=False, mergeQueueEntry=None)
            if failure == "graphql":
                return CompletedProcess(argv, 0, '{"errors":[{"message":"refused"}]}', "")
            if failure == "merged":
                f.node.update(merged=True, state="MERGED", mergeCommit={"oid": OLD}, autoMergeRequest=None)
            if failure == "moved":
                f.node["headRefOid"] = OLD
            return CompletedProcess(argv, 0, '{"data":{"dequeuePullRequest":{"clientMutationId":null}}}', "")
        if "--disable-auto" in argv:
            events.append("disable")
            result = f.run(argv, **kw)
            if failure == "missing":
                del f.node["autoMergeRequest"]
            return result
        events.append("read")
        return f.run(argv, **kw)

    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr("subprocess.run", run)
    # The fixture's tracker can independently return UNKNOWN during teardown.
    status = _st(root, "--report", "--verdict", "request-changes", "--head", HEAD,
                 "--summary", "1. a bug")
    assert status in (cli.OK, cli.CANNOT_TELL)
    expected = ([] if same else ["review"]) + ["read", "dequeue", "read"]
    if failure not in {"moved", "merged"}:
        expected.extend(["disable", "read"])
    assert events == expected
    record = eph.read(root, rec["name"])
    result = record["result"]
    assert result["verdict"] == "request-changes"
    summary = result["summary"]
    assert "signed changes" in summary
    if same:
        assert not record.get("lifecycle_refusal")
        assert "comment posted" in summary and "same account" in summary
        assert "hold:" in summary and "queue and auto-merge off (read back)" in summary
        return
    assert status == cli.CANNOT_TELL and record.get("lifecycle_refusal")
    assert "review NOT posted" in summary
    assert ("RuntimeError" if failure == "exception" else "HTTP 422") in summary
    if failure == "comment":
        assert "comment unproved" in summary
    if failure in {"422", "exception", "comment"}:
        assert "queue and auto-merge off (read back)" in summary
    else:
        assert "disarm unproved" in summary and "disarmed" not in summary
        assert "o/n#3" in summary and "dequeue and disable" in summary

# --- 2. a task job never arms --------------------------------------------------

def _ledger(root, name, job):
    eph.write(root, dict(name=name, job=job, state=eph.LIVE, repo="o/n", pr=7,
                         item="it-1", workspace=str(root / "ws" / name)))


def test_task_job_arming_its_own_pr_after_changes_is_refused(tmp_path, monkeypatch):
    """The replayed incident: changes verdict, then the author task arms."""
    f = ReviewForge()
    cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=f.gh, run=f.run)
    assert f.node["autoMergeRequest"] is None
    signed(monkeypatch, {"approved": True})
    _ledger(tmp_path, "eph-task-def456", "task")
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-def456")
    with pytest.raises(eph.Refused, match="task job eph-task-def456 never arms auto-merge"):
        arm(tmp_path, f)
    assert f.calls == [] and f.node["autoMergeRequest"] is None


def test_task_job_is_refused_even_with_a_clean_approval(tmp_path, monkeypatch):
    f = Forge()
    signed(monkeypatch, {"approved": True})
    _ledger(tmp_path, "eph-task-def456", "task")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-def456")
    with pytest.raises(eph.Refused, match="never arms"):
        arm(tmp_path, f)
    assert f.calls == []
    monkeypatch.delenv("SHANTY_AGENT")  # control: the controller itself still arms
    assert arm(tmp_path, f)[0] == "auto-merge" and len(f.calls) == 1


def test_task_job_found_by_its_workspace_is_refused_without_the_env(tmp_path, monkeypatch):
    f = Forge()
    signed(monkeypatch, {"approved": True})
    _ledger(tmp_path, "eph-task-def456", "task")
    ws = tmp_path / "ws" / "eph-task-def456"
    ws.mkdir(parents=True)
    monkeypatch.chdir(ws)
    with pytest.raises(eph.Refused, match="never arms"):
        arm(tmp_path, f)
    assert f.calls == []


def test_review_job_arms_only_through_its_own_report(tmp_path, monkeypatch):
    from shantytown import gate_verdict as gv
    f = Forge()
    signed(monkeypatch, {"approved": False})
    monkeypatch.setattr(gv, "author_agent", lambda *a, **k: "author-agent")
    _ledger(tmp_path, JOB["name"], "review")
    monkeypatch.setenv("SHANTY_AGENT", JOB["name"])
    with pytest.raises(eph.Refused, match="only through its own approve report"):
        arm(tmp_path, f)
    with pytest.raises(eph.Refused, match="only through its own approve report"):
        arm(tmp_path, f, review_job=dict(JOB, name="eph-review-999999"))
    assert f.calls == []
    assert arm(tmp_path, f, review_job=JOB)[0] == "auto-merge"  # control


def test_unknown_job_kind_never_arms(tmp_path, monkeypatch):
    f = Forge()
    signed(monkeypatch, {"approved": True})
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-0a0a0a")  # no ledger entry
    with pytest.raises(eph.Refused, match="no ledger entry"):
        arm(tmp_path, f)
    assert f.calls == []


def test_claude_task_settings_deny_merge_review_and_api(tmp_path):
    ws = tmp_path / "ws"
    (ws / ".claude").mkdir(parents=True)
    provisioned = {"permissions": {"allow": ["Bash(*)"], "deny": ["AskUserQuestion"],
                                   "defaultMode": "acceptEdits"}, "hooks": {"x": []}}
    path = ws / ".claude" / "settings.local.json"
    path.write_text(json.dumps(provisioned))
    import hashlib
    rec = dict(name="eph-task-def456", job="task", harness="claude", workspace=str(ws),
               state=eph.LIVE, item="it-1",
               kit_settings_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    eph.write(tmp_path, rec)
    assert eph.reapply_attended_settings(tmp_path, rec["name"]) == path
    cfg = json.loads(path.read_text())
    perms = cfg["permissions"]
    assert perms["allow"] == ["Bash(*)"]          # a task keeps its working allowlist
    assert perms["defaultMode"] == "acceptEdits" and cfg["hooks"] == {"x": []}
    assert {"Bash(gh pr merge:*)", "Bash(gh pr review:*)", "Bash(gh api:*)",
            "AskUserQuestion"} <= set(perms["deny"])
    new = eph.read(tmp_path, rec["name"])
    assert new["kit_settings_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    # Control: a Codex task is governed by its exec-policy rules, not this file.
    eph.write(tmp_path, dict(new, harness="codex"))
    before = path.read_bytes()
    assert eph.reapply_attended_settings(tmp_path, rec["name"]) is None
    assert path.read_bytes() == before


# --- 3. the veto is re-read immediately before arming --------------------------

def test_signed_changes_written_after_the_gate_refuses_the_arm(tmp_path, monkeypatch):
    f = Forge()
    # The gate's read approves; the veto's fresh read sees the new REQUEST CHANGES.
    signed(monkeypatch, {"approved": True}, {"approved": False, "blocking": ["changes"]})
    with pytest.raises(eph.Refused, match="requests changes on this head; auto-merge not armed"):
        arm(tmp_path, f)
    assert f.calls == []


def test_unknown_signed_state_at_arming_refuses(tmp_path, monkeypatch):
    f = Forge()
    signed(monkeypatch, {"approved": True}, None)
    with pytest.raises(eph.Refused, match="UNKNOWN signed veto state"):
        arm(tmp_path, f)
    assert f.calls == []


def test_outstanding_change_request_in_history_refuses_at_arming(tmp_path, monkeypatch):
    f = Forge()
    old = {"verdict": "changes", "head": OLD, "at": "2026-12-16T17:00:00Z", "by": "peer"}
    signed(monkeypatch, {"approved": True}, {"approved": True, "history": [old]})
    with pytest.raises(eph.Refused, match="outstanding REQUEST CHANGES"):
        arm(tmp_path, f)
    assert f.calls == []


def test_veto_sees_a_github_change_request_posted_after_the_gate(tmp_path, monkeypatch):
    f = Forge()
    signed(monkeypatch, {"approved": True})
    veto = cli._spawn_veto(a_for(tmp_path), "o/n", 7, "PR_1", HEAD, gh=f.gh)
    assert veto() == ""
    f.reviews.append({"state": "CHANGES_REQUESTED", "user": {"login": "peer"},
                      "commit_id": HEAD, "submitted_at": "2026-12-16T17:20:00Z"})
    assert veto() == "a reviewer's latest review requests changes"


def test_veto_exception_is_unknown_and_refuses():
    from shantytown import pr_auto_merge as auto
    def broken():
        raise OSError("quipu down")
    with pytest.raises(eph.Refused, match="UNKNOWN veto state"):
        auto._vetoed(broken)


def test_approve_after_changes_at_a_new_head_still_arms(tmp_path, monkeypatch):
    f = ReviewForge()
    f.node["autoMergeRequest"] = None
    # st's REQUEST_CHANGES review on the older head, and a human's, both stand at first.
    cli._spawn_request_changes(dict(JOB, head=OLD), OLD, "1. a bug", gh=f.gh,
                               run=lambda argv, **kw: f.run(argv, **kw))
    for review in f.reviews:
        review["commit_id"] = OLD
    human = dict(id=7, state="CHANGES_REQUESTED", commit_id=OLD, body="please fix",
                 user={"login": "human"}, submitted_at="2026-12-16T17:10:00Z")
    history = [{"verdict": "changes", "head": OLD, "at": "2026-12-16T17:20:00Z", "by": "rev-1"},
               {"verdict": "approve", "head": HEAD, "at": "2026-12-16T18:00:00Z", "by": "rev-2"}]
    signed(monkeypatch, {"approved": True, "history": history})
    with pytest.raises(eph.Refused, match="latest review requests changes"):
        arm(tmp_path, f)  # st's own review blocks until the approve clears it
    notes, problem = cli._spawn_clear_own_changes(JOB, HEAD, gh=f.gh, run=f.run)
    assert problem == "" and f.dismissed == [100] and any("read back" in n for n in notes)
    assert arm(tmp_path, f)[0] == "auto-merge" and len(f.calls) == 1
    # A human's REQUEST_CHANGES is never dismissed by st.
    f.calls.clear(); f.node["autoMergeRequest"] = None
    f.reviews.append(human)
    assert cli._spawn_clear_own_changes(JOB, HEAD, gh=f.gh, run=f.run) == ([], "")
    with pytest.raises(eph.Refused, match="latest review requests changes"):
        arm(tmp_path, f)
    assert f.calls == [] and human["state"] == "CHANGES_REQUESTED"


def test_st_change_review_at_the_approved_head_is_not_dismissed():
    f = ReviewForge()
    cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=f.gh, run=f.run)
    assert cli._spawn_clear_own_changes(JOB, HEAD, gh=f.gh, run=f.run) == ([], "")
    assert f.dismissed == [] and f.reviews[0]["state"] == "CHANGES_REQUESTED"


def test_stale_approve_preserves_current_change_review():
    f = ReviewForge()
    cli._spawn_request_changes(JOB, HEAD, "a bug", gh=f.gh, run=f.run)
    notes, problem = cli._spawn_clear_own_changes(JOB, OLD, gh=f.gh, run=f.run)
    assert f.dismissed == [] and f.reviews[0]["state"] == "CHANGES_REQUESTED"
    assert not notes and "stale" in problem


def test_head_is_rechecked_before_each_dismissal():
    f = ReviewForge()
    for _ in range(2):
        cli._spawn_request_changes(JOB, OLD, "a bug", gh=f.gh, run=f.run)

    def moved(path):
        if f.dismissed and path == "repos/o/n/pulls/7":
            return {"head": {"sha": OLD}}
        return f.gh(path)

    notes, problem = cli._spawn_clear_own_changes(JOB, HEAD, gh=moved, run=f.run)
    assert f.dismissed == [100] and len(notes) == 1
    assert "stale" in problem


@pytest.mark.parametrize("stuck", [False, True])
def test_reap_unverified_changes_disarms_without_posting(tmp_path, monkeypatch, stuck):
    from shantytown import job_launch
    f = ReviewForge()
    rec = dict(JOB, state=eph.LIVE, uid_binding={"uid": 1})
    result = {"verdict": "request-changes", "summary": "a bug"}
    endings = []

    def run(argv, **kw):
        if stuck and "--disable-auto" in argv:
            return CompletedProcess(argv, 0, "", "")
        return f.run(argv, **kw)

    monkeypatch.setattr(cli, "_gh_json", f.gh)
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True))
    monkeypatch.setattr(eph, "live", lambda _: [rec])
    monkeypatch.setattr(eph, "reap", lambda *a, **kw: [])
    monkeypatch.setattr(job_launch, "poll", lambda *a: {})
    monkeypatch.setattr(eph, "apply_mailbox", lambda *a: (result, None))
    monkeypatch.setattr(cli, "_spawn_end", lambda *a, **kw: endings.append(a))
    cli._spawn_reap(a_for(tmp_path), quiet=True)
    (ending,) = endings
    assert ending[2] == "blocked" and "signature/scope unproved" in ending[3]
    assert not f.posted
    if stuck:
        assert "disarm unproved" in ending[3] and "disarmed" not in ending[3]
    else:
        assert f.node["autoMergeRequest"] is None and "disarmed" in ending[3]


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("verdict,heading", [("approve", "APPROVE"), ("request-changes", "REQUEST CHANGES")])
def test_review_comment_keeps_public_link_private(store, monkeypatch, forge, verdict, heading):
    from test_ephemeral import _attended_review, _st
    from shantytown import publication_text

    root, rec = _attended_review(store, monkeypatch)
    rec["forge"] = forge
    eph.write(root, rec)
    url = "https://example.test/o/n/pull/3#issuecomment-7"
    comments, items, signed, pointers = [], [], [], []
    monkeypatch.setattr(publication_text, "policy", lambda: SimpleNamespace(
        publication_item_prefix="", publication_denylist={"tracker-id": r"fixture-\d+"}))

    def run(argv, **kw):
        comments.append(kw["input"])
        return CompletedProcess(argv, 0, url, "")

    def post(path, payload):
        comments.append(payload["body"])
        return {"html_url": url}

    real = cli._spawn_post_review_comment
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a: real(*a, run=run))
    monkeypatch.setattr(cli, "_lifecycle_api", lambda job: post)
    monkeypatch.setattr(cli, "_spawn_write_verdict", lambda *a:
                        signed.append(a[-1]) or ("private signing receipt", "private diagnostic"))
    monkeypatch.setattr(cli, "_spawn_result_evidence", lambda a:
                        lambda job, body: items.append((job["item"], body)) or "fixture-456")
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda *a, **kw:
                        lambda item, body: pointers.append((item, body)))
    monkeypatch.setattr(cli, "_spawn_clear_own_changes", lambda *a, **kw: ([], ""))
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **kw: ("armed", "test"))
    monkeypatch.setattr("shantytown.forge_lifecycle.land", lambda *a: ("merged", "test"))
    posted = []
    monkeypatch.setattr(cli, "_spawn_disarm_changes", lambda *a, **kw: ([], ""))
    monkeypatch.setattr(cli, "_spawn_gh_write", lambda argv, payload, run:
                        posted.append(payload) or (None, "refused"))
    findings = f"Check the guard. {rec['item']} {rec['name']} fixture-123"
    assert _st(root, "--report", "--verdict", verdict, "--head", HEAD,
               "--summary", findings) in (cli.OK, cli.CANNOT_TELL)
    expected = (f"{heading} at head {HEAD}\n\nCheck the guard. [redacted] [redacted] [redacted]"
                "\n\nIndependent review by st.\n")
    assert comments == [expected]
    assert signed == [url]
    assert any(item == rec["item"] and "fixture-456" in body for item, body in pointers)
    assert any(item == rec["item"] and url in body and "private signing receipt" in body
               and "private diagnostic" in body for item, body in items)
    if forge == GITHUB and verdict == "request-changes":
        assert [p["body"] for p in posted] == [cli._CHANGES_REVIEW_MARK + "\n" + expected]
    else:
        assert not posted


def test_unproved_scrub_withholds_findings_and_still_blocks(monkeypatch, tmp_path):
    from shantytown import publication_text

    def unavailable(*args):
        raise publication_text.Refused("private error")

    monkeypatch.setattr(publication_text, "redact", unavailable)
    f = ReviewForge()
    _, problem = cli._spawn_request_changes(JOB, HEAD, "private findings", gh=f.gh, run=f.run,
                                            root=tmp_path)
    assert not problem and f.disarms
    assert "[redacted]" in f.posted[0]["body"] and "private" not in f.posted[0]["body"]


def test_request_changes_reports_unsupported_forge_without_contact():
    def unexpected(*args, **kwargs):
        pytest.fail("unsupported forge must never reach a client")

    notes, problem = cli._spawn_request_changes(
        dict(JOB, forge="unknown"), HEAD, "changes", gh=unexpected, run=unexpected)
    assert notes == []
    assert "unsupported forge" in problem


@pytest.mark.parametrize("timeout", [False, True])
def test_native_replay_still_disarms_without_reposting(tmp_path, timeout):
    from shantytown import review_scope as scope
    f = ReviewForge()
    if timeout:
        f.post_reply = "timeout"
    summary = f"REQUEST CHANGES\n{scope.IN}\n1. Fix save | loss\n{scope.OUT}\nPrivate note"
    for _ in range(2):
        f.node["autoMergeRequest"] = {"enabledAt": "rearmed"}
        notes, problem = cli._spawn_request_changes(
            dict(JOB, review_scope="save"), HEAD, summary, root=tmp_path,
            gh=f.gh, run=f.run, comment_posted=True)
        assert bool(problem) == timeout
        assert f.node["autoMergeRequest"] is None
    assert len(f.posted) == 1
    assert f.posted[0]["body"] == (
        f"{cli._CHANGES_REVIEW_MARK}\nREQUEST CHANGES at head {HEAD}\n\nIndependent review by st.\n")
    if timeout:
        assert "UNKNOWN" in problem
    else:
        assert any("review" in note and "read back" in note for note in notes)


@pytest.mark.parametrize("timeout", [False, True])
def test_direct_comment_reuses_only_current_verdict_evidence(tmp_path, monkeypatch, timeout):
    calls = []

    def post(job, verdict, head, summary):
        calls.append((head, verdict))
        return ("", "timeout") if timeout else ("https://example.test/comment", "posted")

    monkeypatch.setattr(cli, "_spawn_post_review_comment", post)
    def send(head, verdict):
        return cli._spawn_direct_review_comment(tmp_path, JOB, verdict, head, "report")

    url, _ = send(HEAD, "approve")
    replay, note = send(HEAD, "approve")
    assert replay == url and ("UNKNOWN" if timeout else "already posted") in note
    send(HEAD, "request-changes")
    send(HEAD, "approve")
    send(OLD, "approve")
    assert calls == [(HEAD, "approve"), (HEAD, "request-changes"),
                     (HEAD, "approve"), (OLD, "approve")]


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "UNKNOWN", "DISMISSED", "wrong-head", "wrong-id"])
def test_native_veto_after_approval(tmp_path, monkeypatch, state):
    f = ReviewForge()
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a: ("https://example.test/c", ""))

    def report(verdict):
        cli._spawn_direct_review_comment(tmp_path, JOB, verdict, HEAD, "report")
        if verdict == "approve":
            return cli._spawn_clear_own_changes(JOB, HEAD, gh=f.gh, run=f.run)
        return cli._spawn_request_changes(JOB, HEAD, "report", root=tmp_path, gh=f.gh, run=f.run)

    assert not report("request-changes")[1]
    old = f.reviews[-1]
    old["state"] = state
    if state == "wrong-head":
        old.update(state="DISMISSED", commit_id=OLD)
    if state == "wrong-id":
        old.update(state="DISMISSED", id=999)
    assert not report("approve")[1]
    for _ in range(2):
        notes, problem = report("request-changes")
        assert bool(problem) == (state not in ("CHANGES_REQUESTED", "DISMISSED"))
        assert f.node["autoMergeRequest"] is None
    assert len(f.posted) == (2 if state == "DISMISSED" else 1)
    if state == "DISMISSED":
        assert f.reviews[-1]["state"] == "CHANGES_REQUESTED"
        assert any(f"review {f.reviews[-1]['id']} " in note for note in notes)


def test_direct_interleaved_blockers_keep_their_own_receipts(tmp_path, monkeypatch):
    from shantytown import review_scope as scope
    bodies = []

    def send(finding, note):
        summary = f"REQUEST CHANGES\n{scope.IN}\n1. Fix {finding} | loss\n{scope.OUT}\nPrivate {note}"
        return cli._spawn_direct_review_comment(
            tmp_path, dict(JOB, review_scope="save"), "request-changes", HEAD, summary)

    def post(job, verdict, head, body):
        bodies.append(body)
        if len(bodies) == 1:
            assert send("load", "first")[0] == "https://example.test/load"
            assert "UNKNOWN" in send("save", "pending")[1]
            return "https://example.test/save", "posted"
        return "https://example.test/load", "posted"

    monkeypatch.setattr(cli, "_spawn_post_review_comment", post)
    assert send("save", "first")[0] == "https://example.test/save"
    for finding in ("save", "load"):
        assert send(finding, "edited")[0] == f"https://example.test/{finding}"
    assert len(bodies) == 2
    assert all("Private" not in body for body in bodies)


def test_bound_review_publication(tmp_path, monkeypatch, publication_tool):
    job = dict(JOB, forge="github")
    eph.write(tmp_path, job)
    eph.bind_review_target(tmp_path, job)
    f = ReviewForge()
    def gh(path):
        if path == "repos/o/n":
            return dict(id=17, full_name="o/n")
        return f.gh(path)
    monkeypatch.setattr(cli, "_gh_json", gh)
    sent = []
    def post(rec, verdict, head, body):
        sent.append(body)
        return "https://example.test/comment", "posted"
    monkeypatch.setattr(cli, "_spawn_post_review_comment", post)
    cli._spawn_direct_review_comment(tmp_path, job, "request-changes", HEAD, "report")
    cli._spawn_request_changes(job, HEAD, "report", root=tmp_path, gh=gh, run=f.run)
    assert [doc["operation"] for doc in publication_tool] == ["comment.create", "review.create"]
    assert sent[0].endswith("`eph-review-abc123`")
    assert f.posted[0]["body"].startswith(cli._CHANGES_REVIEW_MARK)
    assert f.posted[0]["body"].endswith("`eph-review-abc123`")
    with pytest.raises(eph.Refused):
        cli._spawn_direct_review_comment(tmp_path, job, "approve", OLD, "report")
    assert len(sent) == 1

    f.reviews[0]["commit_id"] = OLD
    notes, problem = cli._spawn_clear_own_changes(job, HEAD, root=tmp_path, gh=gh, run=f.run)
    assert notes and not problem
    message = f"superseded by an independent review job's APPROVE at {HEAD}"
    assert publication_tool[-1] == dict(
        operation="review.dismiss", target=f"pulls/7/reviews/100/dismissals@{HEAD}",
        repository="o/n", repository_id=17, agent=job["name"], body=message)
    assert f.dismissal == dict(event="DISMISS", message=(
        message + "\n\n-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) "
        f"agent `{job['name']}`"))


@pytest.mark.parametrize("rid", [None, True, 0, -1, "7", "1/other", 1.5])
def test_invalid_dismissal_id_stops_before_write(rid):
    f = ReviewForge()
    f.reviews.append(dict(id=rid, state="CHANGES_REQUESTED", commit_id=OLD,
                          body=cli._CHANGES_REVIEW_MARK))
    notes, problem = cli._spawn_clear_own_changes(JOB, HEAD, gh=f.gh, run=pytest.fail)
    assert not notes and "invalid review ID" in problem


def test_dismissal_requires_bound_approval(tmp_path, publication_tool):
    job = dict(JOB, forge="github")
    eph.write(tmp_path, job)
    eph.bind_review_target(tmp_path, dict(job, head=OLD))
    f = ReviewForge()
    f.reviews.append(dict(id=7, state="CHANGES_REQUESTED", commit_id=OLD,
                          body=cli._CHANGES_REVIEW_MARK))
    notes, problem = cli._spawn_clear_own_changes(job, HEAD, root=tmp_path, gh=f.gh, run=pytest.fail)
    assert not notes and "publication refused" in problem and not publication_tool


NEW = "c" * 40


@pytest.fixture
def verdict(tmp_path, monkeypatch, publication_tool):
    """Report one verdict of a review launched at HEAD, offline."""
    from types import SimpleNamespace
    state = SimpleNamespace(current=NEW, sent=[], reads=[], requests=publication_tool,
                            job=dict(JOB, forge="github", harness="claude"), number=7)

    def gh(path):
        state.reads.append(path)
        if path == "repos/o/n":
            return dict(id=17, full_name="o/n")
        assert path == "repos/o/n/pulls/7"
        return dict(number=state.number, state="open", head=dict(sha=state.current),
                    base=dict(repo=dict(full_name="o/n")))

    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda rec, verdict, head, body:
                        state.sent.append(body) or ("https://example.test/comment", "posted"))

    def launch(*, bound=True, head=HEAD, **changes):
        state.job.update(changes)
        eph.write(tmp_path, state.job)
        if bound:
            eph.bind_review_target(tmp_path, dict(state.job, head=head))

    def report(head, verdict="approve", **claimed):
        return cli._spawn_direct_review_comment(
            tmp_path, dict(state.job, **claimed), verdict, head, "report")

    state.launch, state.report = launch, report
    state.target = lambda: eph.review_target(tmp_path, state.job["name"])
    return state


def test_attended_verdict_at_its_launch_head_needs_no_second_read(verdict):
    verdict.launch()
    verdict.report(HEAD)
    assert len(verdict.sent) == 1 and verdict.reads == ["repos/o/n"]


@pytest.mark.parametrize("outcome", ["approve", "request-changes"])
def test_attended_verdict_follows_the_pull_request_to_its_current_head(verdict, outcome):
    verdict.launch()
    verdict.report(NEW, outcome)
    body, = verdict.sent
    assert f"at head {NEW}" in body and HEAD not in body
    assert verdict.target()["head"] == HEAD  # the launch binding is history, not rewritten


@pytest.mark.parametrize("launched", ["no target", "no head"])
def test_attended_report_binds_an_unbound_target(verdict, launched):
    verdict.launch(bound=launched == "no head", head=None)
    verdict.report(NEW)
    assert len(verdict.sent) == 1 and verdict.target()["head"] == NEW
    # From here on the binding holds like one written at launch.
    verdict.current = OLD
    with pytest.raises(eph.Refused, match="current head"):
        verdict.report("d" * 40)
    assert len(verdict.sent) == 1


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("head", [OLD, None, "", NEW[:12], NEW.upper()])
def test_attended_verdict_refuses_a_head_that_is_not_current(verdict, bound, head):
    verdict.launch(bound=bound)
    with pytest.raises(eph.Refused):
        verdict.report(head)
    assert not verdict.sent and not verdict.requests
    if not bound:
        with pytest.raises(eph.Refused, match="no pull request was bound"):
            verdict.target()


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("fault", ["record", "answer", "base", "no-pr", "target"])
def test_attended_verdict_refuses_another_pull_request(tmp_path, verdict, monkeypatch, bound, fault):
    if fault == "target" and not bound:
        pytest.skip("needs a target")
    verdict.launch(bound=bound)
    claimed = {}
    if fault == "record":
        claimed = dict(pr=8)
    elif fault == "answer":
        verdict.number = 8
    elif fault == "base":
        gh = cli._gh_json
        monkeypatch.setattr(cli, "_gh_json", lambda path: dict(
            gh(path), base=dict(repo=dict(full_name="other/n"))) if "pulls" in path else gh(path))
    elif fault == "no-pr":
        eph.write(tmp_path, {k: v for k, v in verdict.job.items() if k != "pr"})
    else:
        eph.bind_review_target(tmp_path, dict(verdict.job, pr=8))
    with pytest.raises(eph.Refused):
        verdict.report(NEW, **claimed)
    assert not verdict.sent and not verdict.requests


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("kind", [dict(uid_binding={"uid": 1}), dict(harness="agy")])
def test_unattended_verdict_stays_at_its_launch_head(verdict, bound, kind):
    verdict.launch(bound=bound, **kind)
    with pytest.raises(eph.Refused):
        verdict.report(NEW)
    assert not verdict.sent and not verdict.requests
    if bound:
        verdict.report(HEAD)
        assert len(verdict.sent) == 1


def test_attended_binding_change_request_at_the_newer_head(tmp_path, verdict):
    verdict.launch()
    f = ReviewForge()
    f.info["head"]["sha"] = NEW
    f.info.update(number=7)
    f.info["base"]["repo"] = dict(full_name="o/n")
    gh = lambda path: dict(id=17, full_name="o/n") if path == "repos/o/n" else f.gh(path)
    cli._spawn_request_changes(verdict.job, NEW, "report", root=tmp_path, gh=gh, run=f.run)
    assert f"at head {NEW}" in f.posted[0]["body"] and f.posted[0]["commit_id"] == NEW
