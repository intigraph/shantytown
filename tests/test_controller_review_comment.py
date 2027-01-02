"""The controller, not the review job, posts a Forgejo verdict comment when it
has its own credential: the job token then needs no issue write, which on
Forgejo would also open the label routes a job could use to take a hold off."""
import os
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import cli, config, ephemeral as eph, job_forgejo_auth as auth

JOB_TOKEN = "synthetic-job-token"
CONTROLLER_TOKEN = "synthetic-controller-review-token"
HEAD = "d" * 40


def _cfg(ref="file:/example/controller-review", env=None):
    return SimpleNamespace(ephemeral=SimpleNamespace(forge_review_token_ref=ref),
                           env=env or {"SHANTY_FORGE_URL": "https://forge.example"})


def _job(root, name="eph-review-abc123", *, bind=True, **extra):
    rec = {**dict(name=name, job="review", state=eph.DONE, forge="forgejo",
                  repo="example/project", pr=7, item="it-1", spawned_at=1.0), **extra}
    eph.write(root, rec)
    if bind:
        # What the launch writes; `extra` is what the record says later.
        eph.bind_review_target(root, dict(name=name, forge="forgejo", repo="example/project",
                                           pr=7, head=HEAD))
    return rec


class Forge:
    """A Forgejo issue-comment API that remembers what it was sent."""

    def __init__(self, fail=None, altered=False):
        self.calls, self.fail, self.altered = [], fail, altered

    def __call__(self, path, body=None, **kwargs):
        self.calls.append((path, body))
        if self.fail:
            raise self.fail
        if body is not None:
            self.body = body["body"]
            return {"id": 41, "html_url": "https://forge.example/example/project/pulls/7#issuecomment-41"}
        assert path == "repos/example/project/issues/comments/41"
        return {"id": 41, "body": self.body + ("x" if self.altered else "")}


@pytest.fixture
def quiet_items(monkeypatch):
    notes = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, actor=None: lambda item, body: notes.append((actor, item, body)))
    return notes


# --- configuration ------------------------------------------------------------

def test_the_controller_reference_is_unset_by_default(tmp_path):
    assert config._ephemeral(tmp_path, {}).forge_review_token_ref is None
    assert config.Ephemeral().forge_review_token_ref is None


@pytest.mark.parametrize("ref", ["secret:EXAMPLE_REVIEW", "file:/example/review-token"])
def test_the_controller_reference_accepts_file_and_secret(tmp_path, ref):
    assert config._ephemeral(tmp_path, {"forge_review_token_ref": ref}).forge_review_token_ref == ref


def test_the_controller_reference_refuses_the_environment(tmp_path):
    # Every job the controller launches inherits its environment.
    with pytest.raises(config.ConfigError, match="never env:"):
        config._ephemeral(tmp_path, {"forge_review_token_ref": "env:EXAMPLE_REVIEW"})


def test_the_controller_reference_refuses_a_literal_or_the_job_reference(tmp_path):
    with pytest.raises(config.ConfigError, match="reference, never a value"):
        config._ephemeral(tmp_path, {"forge_review_token_ref": "a-literal-token"})
    with pytest.raises(config.ConfigError, match="must differ"):
        config._ephemeral(tmp_path, {"forge_token_ref": "secret:SAME",
                                     "forge_review_token_ref": "secret:SAME"})


def test_only_a_forgejo_job_with_the_reference_is_routed_to_the_controller():
    policy = SimpleNamespace(forge_review_token_ref="secret:EXAMPLE_REVIEW")
    assert cli._spawn_controller_posts_review({"forge": "forgejo"}, policy)
    assert not cli._spawn_controller_posts_review({"forge": "github"}, policy)
    assert not cli._spawn_controller_posts_review(
        {"forge": "forgejo"}, SimpleNamespace(forge_review_token_ref=None))


# --- the job never holds the controller credential ----------------------------

@pytest.mark.parametrize("job", ["review", "task"])
def test_the_job_environment_lacks_the_controller_credential(tmp_path, monkeypatch, job):
    job_file = tmp_path / "job-token"
    job_file.write_text(JOB_TOKEN + "\n")
    controller_file = tmp_path / "controller-token"
    controller_file.write_text(CONTROLLER_TOKEN + "\n")
    tmp_path.joinpath("shantytown.toml").write_text(
        '[env]\nSHANTY_FORGE_URL = "https://forge.example"\n[ephemeral]\n'
        f'forge_token_ref = "file:{job_file}"\nforge_review_token_ref = "file:{controller_file}"\n')
    rec = dict(name=f"eph-{job}-abc123", repo="example/project", workspace=str(tmp_path))

    def run(argv, **kwargs):
        assert argv[0] == "git", "only the job reference may be resolved"
        return SimpleNamespace(returncode=0, stdout="git@forge.example:example/project.git")
    # Even a controller that holds the review token in its own environment
    # hands a job none of it.
    inherited = {"SHANTY_FORGE_TOKEN": CONTROLLER_TOKEN, "PATH": os.environ.get("PATH", "")}
    env = auth.environment(tmp_path, rec, environ=inherited, run=run)
    assert env["SHANTY_FORGE_TOKEN"] == JOB_TOKEN
    assert all(CONTROLLER_TOKEN not in value for value in env.values())
    launch = auth.wrap(SimpleNamespace(name=rec["name"]), "/usr/bin/example-harness", tmp_path)
    assert CONTROLLER_TOKEN not in launch and str(controller_file) not in launch


def test_the_controller_request_uses_only_the_controller_credential(tmp_path):
    seen = []

    def resolve(ref, **kwargs):
        seen.append(ref)
        return CONTROLLER_TOKEN + "\n"
    env = cli._spawn_review_comment_environment(
        _cfg(), tmp_path, resolve=resolve,
        environ={"SHANTY_FORGE_TOKEN": JOB_TOKEN, "SHANTY_FORGE_TOKEN_FILE": "/job/token",
                 "SHANTY_FORGE_AUTH_ERROR": "1", "SHANTY_FORGE_HOST_ALIASES": "alias.example"})
    assert seen == ["file:/example/controller-review"]
    assert env == {"SHANTY_FORGE_URL": "https://forge.example",
                   "SHANTY_FORGE_HOST_ALIASES": "alias.example",
                   "SHANTY_FORGE_TOKEN": CONTROLLER_TOKEN}


# --- queue in the job, post in the controller ---------------------------------

def test_the_job_queues_and_the_controller_posts_the_same_body(tmp_path, quiet_items):
    rec = _job(tmp_path)
    url, note = cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    assert (url, note) == ("", cli.REVIEW_COMMENT_QUEUED)
    assert eph.read(tmp_path, rec["name"])["review_comment"]["state"] == "queued"
    forge = Forge()
    a = SimpleNamespace(root=tmp_path)
    assert cli._spawn_post_queued_review_comments(a, _cfg(), request=forge) == []
    expected = cli._public_review_body(rec, "approve", HEAD, "1. sound")
    assert forge.calls[0] == ("repos/example/project/issues/7/comments", {"body": expected})
    assert forge.body.startswith(f"APPROVE at head {HEAD}\n")
    # The verdict reader accepts exactly this first line.
    assert eph._VERDICT_COMMENT.fullmatch(forge.body.split("\n", 1)[0])
    stored = eph.read(tmp_path, rec["name"])["review_comment"]
    assert stored["state"] == "posted" and stored["id"] == 41 and stored["head"] == HEAD
    assert "summary" not in stored
    assert quiet_items == [(rec["name"], "it-1", "forge verdict comment posted "
                            "https://forge.example/example/project/pulls/7#issuecomment-41 (read back); "
                            + cli.REVIEW_COMMENT_QUEUED_APPROVE)]
    # Posted once: the next pass sends nothing.
    assert cli._spawn_post_queued_review_comments(a, _cfg(), request=forge) == []
    assert len(forge.calls) == 2


def test_an_unacknowledged_post_is_unknown_and_never_sent_again(tmp_path, quiet_items):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "request-changes", HEAD, "1. broken")
    forge = Forge(fail=OSError("timed out"))
    a = SimpleNamespace(root=tmp_path)
    problems = cli._spawn_post_queued_review_comments(a, _cfg(), request=forge)
    assert problems == [f"{rec['name']}: forge verdict comment acknowledgement UNKNOWN: OSError"]
    assert eph.read(tmp_path, rec["name"])["review_comment"]["state"] == "unknown"
    assert cli._spawn_post_queued_review_comments(a, _cfg(), request=forge) == []
    assert len(forge.calls) == 1


def test_a_read_back_that_differs_is_not_posted(tmp_path, quiet_items):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    problems = cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(), request=Forge(altered=True))
    assert problems and "UNKNOWN: ValueError" in problems[0]
    assert eph.read(tmp_path, rec["name"])["review_comment"]["state"] == "unknown"


def test_an_unreadable_credential_sends_nothing_and_keeps_the_comment(tmp_path, quiet_items, monkeypatch):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    monkeypatch.setattr(cli, "_gh_json", lambda *a, **k: pytest.fail("forge reached"))
    problems = cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(ref=f"file:{tmp_path / 'missing'}"))
    assert len(problems) == 1 and "controller credential unavailable" in problems[0]
    assert eph.read(tmp_path, rec["name"])["review_comment"]["state"] == "queued"
    assert quiet_items == []


def test_without_the_reference_the_controller_posts_nothing(tmp_path, quiet_items):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    forge = Forge()
    assert cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(ref=None), request=forge) == []
    assert forge.calls == []


def test_a_second_report_does_not_queue_a_second_verdict(tmp_path, quiet_items):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    cli._spawn_post_queued_review_comments(SimpleNamespace(root=tmp_path), _cfg(), request=Forge())
    _url, note = cli._spawn_queue_review_comment(tmp_path, rec["name"], "request-changes", HEAD, "2.")
    assert "already handed" in note
    assert eph.read(tmp_path, rec["name"])["review_comment"]["state"] == "posted"


def test_the_post_runs_in_the_controller_not_in_a_child_with_the_job_environment(tmp_path, quiet_items,
                                                                                  monkeypatch):
    """No subprocess is started to post: the request is made by this process,
    the controller's reap pass, with the environment built for it."""
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    token = tmp_path / "controller-token"
    token.write_text(CONTROLLER_TOKEN)
    used = []

    def api(job, github, *, environ=None):
        used.append(environ)
        return Forge()
    monkeypatch.setattr("shantytown.forge_lifecycle.api", api)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("child process"))
    monkeypatch.setenv("SHANTY_FORGE_TOKEN", JOB_TOKEN)
    assert cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(ref=f"file:{token}")) == []
    assert used and used[0]["SHANTY_FORGE_TOKEN"] == CONTROLLER_TOKEN


# --- the reap pass posts a verified verdict before any landing step -----------

class Reap:
    """One verified mailbox verdict through the controller's reap pass."""

    def __init__(self, tmp_path, monkeypatch, verdict, *, token=True, forge=None):
        from shantytown import job_launch, job_review
        self.root, self.order, self.endings = tmp_path, [], []
        ref = tmp_path / "controller-token"
        if token:
            ref.write_text(CONTROLLER_TOKEN)
        self.forge = forge or Forge()
        self.rec = _job(tmp_path, state=eph.LIVE, uid_binding={"uid": 1, "sha256": "s"})
        self.result = {"verdict": verdict, "summary": "1. as found",
                       "review": {"head": HEAD}, "item": None}
        cfg = SimpleNamespace(ephemeral=SimpleNamespace(forge_review_token_ref=f"file:{ref}"),
                              env={"SHANTY_FORGE_URL": "https://forge.example"})
        monkeypatch.setattr(cli, "_spawn_verdict_policy", lambda a: (cfg.ephemeral, cfg))
        monkeypatch.setattr(cli, "_panes", lambda _: SimpleNamespace(exists=lambda _: True))
        monkeypatch.setattr(eph, "live", lambda _: [self.rec])
        monkeypatch.setattr(eph, "reap", lambda *a, **kw: [])
        monkeypatch.setattr(job_launch, "poll", lambda *a: {})
        monkeypatch.setattr(job_launch, "load", lambda name: ({"uid": 1, "principal": name}, "s"))
        monkeypatch.setattr(job_review, "confirmed", lambda spec, result: True)
        monkeypatch.setattr(eph, "apply_mailbox", lambda *a: (self.result, None))
        monkeypatch.setattr(cli, "_spawn_end", lambda *a, **kw: self.endings.append(a))

        def api(job, github, *, environ=None):
            assert environ["SHANTY_FORGE_TOKEN"] == CONTROLLER_TOKEN
            def send(path, body=None):
                self.order.append("comment")
                return self.forge(path, body)
            return send
        monkeypatch.setattr("shantytown.forge_lifecycle.api", api)

        def step(name, value):
            def run(*a, **k):
                self.order.append(name)
                return value
            monkeypatch.setattr(cli, name, run)
        step("_spawn_clear_own_changes", ([], ""))
        step("_spawn_release_own_hold", ([], ""))
        step("_spawn_land_approval", ("armed", "auto-merge armed (read back)"))
        step("_spawn_request_changes", ([], ""))

    def run(self):
        cli._spawn_reap(SimpleNamespace(root=self.root, dry_run=False), quiet=True)
        (ending,) = self.endings
        return ending


@pytest.mark.parametrize("fault", ["principal", "uid", "digest"])
def test_bound_approval_requires_launch_identity(tmp_path, monkeypatch, quiet_items, fault):
    from shantytown import job_launch
    reap = Reap(tmp_path, monkeypatch, "approve")
    spec = {"uid": 2 if fault == "uid" else 1,
            "principal": "other" if fault == "principal" else reap.rec["name"]}
    monkeypatch.setattr(job_launch, "load", lambda name: (spec, "bad" if fault == "digest" else "s"))
    assert reap.run()[2] == "blocked"
    assert not reap.order and not reap.forge.calls


def test_a_verified_approve_is_posted_before_the_landing_and_without_its_receipt(
        tmp_path, monkeypatch, quiet_items):
    reap = Reap(tmp_path, monkeypatch, "approve")
    ending = reap.run()
    # The comment exists before any landing step reads the PR.
    assert reap.order == ["comment", "comment", "_spawn_clear_own_changes",
                          "_spawn_release_own_hold", "_spawn_land_approval"]
    # The public body is the report as the job gave it, never the landing notes.
    assert reap.forge.body == cli._public_review_body(reap.rec, "approve", HEAD, "1. as found")
    assert "auto-merge" not in reap.forge.body
    assert ending[2] == "approve" and "auto-merge armed" in ending[3]
    assert "forge verdict comment posted" in ending[3]
    stored = eph.read(tmp_path, reap.rec["name"])
    assert stored["review_comment"]["state"] == "posted" and stored["reviewed_head"] == HEAD


@pytest.mark.parametrize("verdict", ["approve", "request-changes"])
@pytest.mark.parametrize("bound", [True, False])
def test_an_isolated_review_keeps_its_followup_outcome(tmp_path, monkeypatch, quiet_items, verdict, bound):
    from shantytown import job_launch, review_scope
    from tests.test_review_followups import Board, LINE
    reap = Reap(tmp_path, monkeypatch, verdict)
    reap.rec = _job(tmp_path, state=eph.LIVE, uid_binding={"uid": 1, "sha256": "s"}, head=HEAD,
                    item="task-1", review_scope="Save safely", tagged_followups=True)
    blocker = "" if verdict == "approve" else "1. Save loses data | Reproduced\n"
    reap.result["summary"] = (f"{'APPROVE' if verdict == 'approve' else 'REQUEST CHANGES'}\n"
                              f"{review_scope.IN}\n{blocker}{review_scope.OUT}\n{LINE}")
    target = dict(job="review", item="task-1" if bound else "task-2",
                  repo="example/project", pr=7, head=HEAD)
    monkeypatch.setattr(job_launch, "load", lambda name: (
        {"uid": 1, "principal": name, "request": target, "review": target}, "s"))
    board = Board()
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    assert reap.run()[2] == verdict
    filing = eph.read(tmp_path, reap.rec["name"])["followup_filing"]
    assert filing["state"] == ("filed" if bound else "refused")
    assert len(board.creates) == bound


def test_an_isolated_review_files_after_a_board_outage(tmp_path, monkeypatch, quiet_items):
    from shantytown import job_launch, review_followups, review_scope
    from tests.test_review_followups import Board, LINE
    reap = Reap(tmp_path, monkeypatch, "approve")
    reap.rec = _job(tmp_path, state=eph.LIVE, uid_binding={"uid": 1, "sha256": "s"}, head=HEAD,
                    item="task-1", review_scope="Save safely", tagged_followups=True)
    reap.result["summary"] = f"APPROVE\n{review_scope.IN}\n{review_scope.OUT}\n{LINE}"
    target = dict(job="review", item="task-1", repo="example/project", pr=7, head=HEAD)
    monkeypatch.setattr(job_launch, "load", lambda name: (
        {"uid": 1, "principal": name, "request": target, "review": target}, "s"))
    board = Board()
    board.reads_left = 0
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    _, name, verdict, summary, cause = reap.run()
    eph.record_result(tmp_path, name, verdict, summary, cause, 2.0)
    assert eph.read(tmp_path, name)["followup_filing"]["state"] == "pending" and not board.creates
    board.reads_left = None
    for _ in range(2):
        review_followups.file_pending(tmp_path, lambda: board)
        assert eph.read(tmp_path, name)["followup_filing"]["state"] == "filed"
        assert len(board.creates) == 1
    # A request that no launch spec was compared with is neither filed nor waited for.
    rec = {**eph.read(tmp_path, name), "followup_filing": {"state": "pending"}}
    assert not review_followups.awaits_filing(rec)
    assert review_followups.awaits_filing({**rec, "uid_binding": None})


@pytest.mark.parametrize("lost", [False, True])
def test_unconfirmed_comment_replay_preserves_landing(tmp_path, monkeypatch, quiet_items, lost):
    reap = Reap(tmp_path, monkeypatch, "approve")
    if lost:
        def timeout(*args):
            reap.order.append("_spawn_land_approval")
            raise TimeoutError("lost acknowledgement")
        monkeypatch.setattr(cli, "_spawn_land_approval", timeout)

    first = reap.run()
    landing = eph.read(tmp_path, reap.rec["name"])["landing"]
    assert landing["state"] == ("unproved" if lost else "armed")
    assert ("lost acknowledgement" if lost else "auto-merge armed") in first[3]

    reap.endings.clear()
    monkeypatch.setattr(cli, "_spawn_controller_review_comment", lambda *a: ("unknown", "unconfirmed"))
    replay = reap.run()
    assert reap.order.count("_spawn_land_approval") == 1
    assert eph.read(tmp_path, reap.rec["name"])["landing"] == landing
    assert replay[3] == first[3]


@pytest.mark.parametrize("failure", ["credential", "unacknowledged"])
def test_an_approve_whose_comment_is_not_posted_runs_no_landing_step(
        tmp_path, monkeypatch, quiet_items, failure):
    reap = Reap(tmp_path, monkeypatch, "approve", token=failure != "credential",
                forge=Forge(fail=OSError("timed out")) if failure == "unacknowledged" else None)
    ending = reap.run()
    assert not {"_spawn_clear_own_changes", "_spawn_release_own_hold",
                "_spawn_land_approval"} & set(reap.order)
    assert cli.REVIEW_COMMENT_LANDING_HELD in ending[3]
    stored = eph.read(tmp_path, reap.rec["name"])
    assert stored["landing"]["state"] == "unproved"
    assert stored["review_comment"]["state"] == ("queued" if failure == "credential" else "unknown")
    # Sent once at most, even with the pass's own queue drain after it.
    assert reap.order.count("comment") == (0 if failure == "credential" else 1)


def test_a_forgejo_request_changes_not_posted_says_the_veto_is_unknown(
        tmp_path, monkeypatch, quiet_items):
    reap = Reap(tmp_path, monkeypatch, "request-changes", token=False)
    ending = reap.run()
    assert ending[2] == "request-changes"
    assert cli.REVIEW_COMMENT_VETO_UNKNOWN in ending[3]
    assert eph.read(tmp_path, reap.rec["name"])["review_comment"]["state"] == "queued"


def test_a_posted_request_changes_relies_on_the_veto_without_a_warning(
        tmp_path, monkeypatch, quiet_items):
    reap = Reap(tmp_path, monkeypatch, "request-changes")
    ending = reap.run()
    assert reap.order[:2] == ["comment", "comment"]
    assert reap.order.index("_spawn_request_changes") == 2
    assert cli.REVIEW_COMMENT_VETO_UNKNOWN not in ending[3]
    assert reap.forge.body.startswith(f"REQUEST CHANGES at head {HEAD}\n")


# --- a pass that stopped mid-post, and the archive ---------------------------

def _posting(root, at):
    rec = _job(root)
    eph.write(root, {**rec, "review_comment": {"state": "posting", "verdict": "approve",
                                               "head": HEAD, "summary": "1.", "at": at}})
    return rec


def test_a_post_a_stopped_pass_left_is_unknown_on_the_item_and_never_resent(tmp_path, quiet_items):
    rec = _posting(tmp_path, at=1000.0)
    forge = Forge()
    a = SimpleNamespace(root=tmp_path)
    now = 1000.0 + cli.REVIEW_COMMENT_STALE_S + 1
    problems = cli._spawn_post_queued_review_comments(a, _cfg(), request=forge, now=now)
    assert problems and "a pass stopped while posting" in problems[0]
    stored = eph.read(tmp_path, rec["name"])["review_comment"]
    assert stored["state"] == "unknown" and stored["error"] == "interrupted"
    assert "summary" not in stored
    assert [n[1] for n in quiet_items] == ["it-1"] and "UNKNOWN" in quiet_items[0][2]
    assert forge.calls == []
    # Reported once: the next pass finds nothing left to judge.
    assert cli._spawn_post_queued_review_comments(a, _cfg(), request=forge, now=now) == []


def test_a_post_still_in_flight_is_left_alone(tmp_path, quiet_items):
    rec = _posting(tmp_path, at=1000.0)
    assert cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(), request=Forge(), now=1010.0) == []
    assert eph.read(tmp_path, rec["name"])["review_comment"]["state"] == "posting"
    assert quiet_items == []


@pytest.mark.parametrize("state", ["queued", "posting"])
def test_an_unposted_verdict_is_reported_and_kept_hot_not_archived(tmp_path, monkeypatch, state):
    from shantytown import ephemeral_archive as archive, terminal_verification
    rec = _job(tmp_path, result={"verdict": "approve", "summary": "s", "at": 1.0},
               review_comment={"state": state, "verdict": "approve", "head": HEAD, "summary": "s"})
    monkeypatch.setattr(archive, "result_event_delivered", lambda root, name: True)
    monkeypatch.setattr(terminal_verification, "finalized", lambda rec: True)
    monkeypatch.setattr(eph, "_ended_trees", lambda rec: [])
    now = 1.0 + archive.ARCHIVE_AFTER_S + 10
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), now) == \
        archive.VERDICT_COMMENT_PENDING
    lines = archive.archive_pass(tmp_path, now)
    assert lines == [f"ledger archive: kept 1 records hot, verdict comment not yet posted: {rec['name']}"]
    assert archive.archived_path(tmp_path, rec["name"]) is None
    # Once posted it archives as before.
    eph.write(tmp_path, {**eph.read(tmp_path, rec["name"]),
                         "review_comment": {"state": "posted", "verdict": "approve", "head": HEAD}})
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, rec["name"]), now) is None


def test_a_missing_credential_still_puts_the_interrupted_note_on_the_item(tmp_path, quiet_items):
    """The stale entry is now UNKNOWN, so no later pass reports it: the note
    must reach the item even when the queued sends are skipped."""
    stale = _posting(tmp_path, at=1000.0)
    waiting = _job(tmp_path, name="eph-review-def456", item="it-2")
    cli._spawn_queue_review_comment(tmp_path, waiting["name"], "approve", HEAD, "1. sound")
    now = 1000.0 + cli.REVIEW_COMMENT_STALE_S + 1
    problems = cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(ref=f"file:{tmp_path / 'missing'}"), now=now)
    assert any("a pass stopped while posting" in p for p in problems)
    assert any("controller credential unavailable" in p for p in problems)
    assert [(actor, item) for actor, item, _ in quiet_items] == [(stale["name"], "it-1")]
    assert "UNKNOWN" in quiet_items[0][2]
    assert eph.read(tmp_path, waiting["name"])["review_comment"]["state"] == "queued"


@pytest.mark.parametrize("field, value, reason", [
    ("job", "task", "not a review job"),
    ("forge", "github", "not a Forgejo job"),
    ("verdict", "merged", "unknown verdict"),
])
def test_the_drain_posts_only_a_review_verdict_on_forgejo(tmp_path, quiet_items, field, value, reason):
    rec = _job(tmp_path, **({field: value} if field != "verdict" else {}))
    cli._spawn_queue_review_comment(tmp_path, rec["name"],
                                    value if field == "verdict" else "approve", HEAD, "1. sound")
    forge = Forge()
    problems = cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(), request=forge)
    assert forge.calls == []
    assert len(problems) == 1 and reason in problems[0]
    stored = eph.read(tmp_path, rec["name"])["review_comment"]
    assert stored["state"] == "refused" and "summary" not in stored
    # Reported once, never posted later.
    assert cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), _cfg(), request=forge) == []
    assert forge.calls == []


def test_an_already_posted_entry_reports_posted_not_handed(tmp_path, quiet_items, monkeypatch):
    rec = _job(tmp_path)
    url = "https://forge.example/example/project/pulls/7#issuecomment-41"
    eph.write(tmp_path, {**rec, "review_comment": {"state": "posted", "verdict": "approve",
                                                   "head": HEAD, "id": 41, "url": url}})
    monkeypatch.setattr(cli, "_spawn_review_comment_sender",
                        lambda *a, **k: pytest.fail("nothing to send"))
    a = SimpleNamespace(root=tmp_path)
    assert cli._spawn_controller_review_comment(a, _cfg(), rec["name"], "approve", HEAD, "1.") == \
        ("posted", f"forge verdict comment already posted {url}")
    # A posted verdict for another head or verdict is not this one.
    state, note = cli._spawn_controller_review_comment(a, _cfg(), rec["name"], "approve", "e" * 40, "1.")
    assert state == "handed" and "already handed" in note and "posted" in note


# --- only the pull request bound at launch ------------------------------------

def _drain(root, forge, **kwargs):
    return cli._spawn_post_queued_review_comments(SimpleNamespace(root=root), _cfg(),
                                                  request=forge, **kwargs)


def _refused_once(root, name, forge, reason):
    problems = _drain(root, forge)
    assert forge.calls == []
    assert len(problems) == 1 and problems[0].startswith(name) and reason in problems[0]
    stored = eph.read(root, name)["review_comment"]
    assert stored["state"] == "refused" and "summary" not in stored
    # Reported once, never tried again.
    assert _drain(root, forge) == [] and forge.calls == []


@pytest.mark.parametrize("field, value", [
    ("pr", 8), ("pr", "7"), ("pr", None), ("repo", "example/other"), ("repo", None)])
def test_a_record_that_names_another_pull_request_is_refused(tmp_path, quiet_items, field, value):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    eph.write(tmp_path, {**eph.read(tmp_path, rec["name"]), field: value})
    _refused_once(tmp_path, rec["name"], Forge(), f"{field} is not the one bound at launch")
    # Nothing was queued for a lead to land.
    assert cli.REVIEW_COMMENT_QUEUED_APPROVE not in quiet_items[0][2]


def test_a_verdict_on_another_head_is_refused(tmp_path, quiet_items):
    rec = _job(tmp_path)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", "e" * 40, "1. sound")
    _refused_once(tmp_path, rec["name"], Forge(), "head is not the one bound at launch")


def test_pr_one_is_not_the_boolean_true(tmp_path, quiet_items):
    rec = _job(tmp_path, pr=True)
    eph.bind_review_target(tmp_path, {**rec, "pr": 1, "head": HEAD})
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    _refused_once(tmp_path, rec["name"], Forge(), "pr is not the one bound at launch")


def test_a_job_without_a_bound_target_is_refused(tmp_path, quiet_items):
    rec = _job(tmp_path, bind=False)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    _refused_once(tmp_path, rec["name"], Forge(), "no pull request was bound at launch")


@pytest.mark.parametrize("body, reason", [
    ("not json", "unreadable"), ("[]", "malformed"),
    ('{"name": "eph-review-def456", "forge": "forgejo", "repo": "example/project", "pr": 7}', "malformed"),
    ('{"name": "eph-review-abc123", "forge": "forgejo", "repo": "example/project", "pr": 7, "head": null}',
     "no head was bound"),
])
def test_a_bound_target_that_is_not_whole_is_refused(tmp_path, quiet_items, body, reason):
    rec = _job(tmp_path)
    eph.review_target_path(tmp_path, rec["name"]).write_text(body)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    _refused_once(tmp_path, rec["name"], Forge(), reason)


def test_a_bound_target_others_can_write_is_refused(tmp_path, quiet_items):
    rec = _job(tmp_path)
    eph.review_target_path(tmp_path, rec["name"]).chmod(0o666)
    cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1. sound")
    _refused_once(tmp_path, rec["name"], Forge(), "unreadable")


def test_a_mailbox_verdict_on_another_pull_request_runs_no_landing_step(
        tmp_path, monkeypatch, quiet_items):
    reap = Reap(tmp_path, monkeypatch, "approve")
    reap.rec["pr"] = 8
    eph.write(tmp_path, reap.rec)
    ending = reap.run()
    assert reap.order == [] and reap.forge.calls == []
    assert "pr is not the one bound at launch" in ending[3]
    assert cli.REVIEW_COMMENT_LANDING_HELD in ending[3]


def test_archiving_a_record_drops_its_bound_target(tmp_path):
    from shantytown import ephemeral_archive as archive
    rec = _job(tmp_path)
    with eph.lock(tmp_path):
        archive.move(tmp_path, rec)
    assert eph.read(tmp_path, rec["name"])["name"] == rec["name"]
    assert not eph.review_target_path(tmp_path, rec["name"]).exists()


# --- a malformed entry is marked and never stops the others -------------------

def _beside_good_ones(root, entry, **extra):
    """A bad entry between two good ones, by the drain's own order."""
    good = [_job(root, name=name) for name in ("eph-review-aaaaaa", "eph-review-cccccc")]
    # Keep both sends observable even when identical verdicts share a receipt.
    for rec, verdict in zip(good, ("approve", "request-changes")):
        cli._spawn_queue_review_comment(root, rec["name"], verdict, HEAD, "1. finding")
    bad = _job(root, name="eph-review-bbbbbb", **extra)
    eph.write(root, {**bad, "review_comment": entry})
    return [rec["name"] for rec in good], bad["name"]


GOOD = {"state": "queued", "verdict": "approve", "head": HEAD, "summary": "1. sound"}


@pytest.mark.parametrize("entry, extra, state", [
    ({**GOOD, "state": "posting", "at": "yesterday"}, {}, "unknown"),
    ({**GOOD, "state": "posting", "at": ["x"]}, {}, "unknown"),
    ({**GOOD, "state": "posting", "at": True}, {}, "unknown"),
    ({**GOOD, "state": "posting", "at": float("nan")}, {}, "unknown"),
    ({**GOOD, "state": "posting", "at": 10 ** 400}, {}, "unknown"),
    ({**GOOD, "state": "posting", "at": 9e12}, {}, "unknown"),
    ({**GOOD, "state": "posting"}, {}, "unknown"),
    ({**GOOD, "at": "yesterday"}, {}, "refused"),
    ({"state": "queued"}, {}, "refused"),
    ({**GOOD, "summary": None}, {}, "refused"),
    ({**GOOD, "summary": 7}, {}, "refused"),
    ({**GOOD, "head": 7}, {}, "refused"),
    ({**GOOD, "verdict": ["approve"]}, {}, "refused"),
    ({**GOOD, "state": ["queued"]}, {}, "refused"),
    ({"verdict": "approve"}, {}, "refused"),
    ("queued", {}, "refused"),
    ([1], {}, "refused"),
    (GOOD, {"item": 7}, "refused"),
])
def test_a_malformed_entry_is_marked_and_the_others_are_still_posted(
        tmp_path, quiet_items, entry, extra, state):
    good, bad = _beside_good_ones(tmp_path, entry, **extra)
    forge = Forge()
    problems = _drain(tmp_path, forge)
    for name in good:
        assert eph.read(tmp_path, name)["review_comment"]["state"] == "posted"
    assert len(forge.calls) == 4
    assert [p.split(":")[0] for p in problems] == [bad]
    assert eph.read(tmp_path, bad)["review_comment"]["state"] == state
    # Not tried again.
    assert _drain(tmp_path, forge) == [] and len(forge.calls) == 4


@pytest.mark.parametrize("named", ["eph-review-aaaaaa", None])
def test_a_record_with_another_jobs_name_does_not_touch_that_job(tmp_path, quiet_items, named):
    good, bad = _beside_good_ones(tmp_path, GOOD)
    path = eph.record_path(tmp_path, bad)
    import json
    path.write_text(json.dumps({**json.loads(path.read_text()), "name": named}))
    forge = Forge()
    problems = _drain(tmp_path, forge)
    assert len(forge.calls) == 4 and len(problems) == 1 and "names another job" in problems[0]
    assert eph.read(tmp_path, good[0])["review_comment"]["state"] == "posted"
    assert eph.read(tmp_path, bad)["review_comment"]["state"] == "refused"
    assert _drain(tmp_path, forge) == [] and len(forge.calls) == 4


def test_an_entry_that_cannot_be_marked_does_not_stop_the_others(tmp_path, quiet_items):
    good, bad = _beside_good_ones(tmp_path, GOOD)
    # The ledger refuses to replace a record that others can write.
    eph.record_path(tmp_path, bad).chmod(0o666)
    forge = Forge()
    problems = _drain(tmp_path, forge)
    assert len(forge.calls) == 4 and len(problems) == 1 and "not settled" in problems[0]
    assert all(eph.read(tmp_path, n)["review_comment"]["state"] == "posted" for n in good)


def test_a_second_report_over_a_malformed_entry_does_not_raise(tmp_path):
    rec = _job(tmp_path, review_comment="queued")
    _url, note = cli._spawn_queue_review_comment(tmp_path, rec["name"], "approve", HEAD, "1.")
    assert "already handed" in note


# --- the body is built without the ledger lock --------------------------------

def _while_rendering(monkeypatch, act):
    """Run `act` once at the point where the body is redacted. The redaction
    reads the tracker, which can take minutes when the tracker is slow."""
    from shantytown import publication_text
    real, ran = publication_text.redact, []

    def redact(*args, **kwargs):
        if not ran:
            ran.append(True)
            act()
        return real(*args, **kwargs)
    monkeypatch.setattr(publication_text, "redact", redact)
    return ran


def _change(root, name, **fields):
    eph.write(root, {**eph.read(root, name), **fields})


@pytest.mark.parametrize("path", ["drain", "mailbox"])
def test_the_ledger_is_not_locked_while_the_body_is_built(tmp_path, monkeypatch, quiet_items, path):
    held = []
    if path == "mailbox":
        reap = Reap(tmp_path, monkeypatch, "approve")
        name, run = reap.rec["name"], reap.run
    else:
        name = _job(tmp_path)["name"]
        cli._spawn_queue_review_comment(tmp_path, name, "approve", HEAD, "1. sound")
        run = lambda: _drain(tmp_path, Forge())  # noqa: E731
    _while_rendering(monkeypatch, lambda: held.append(eph.lock_held(tmp_path)))
    run()
    assert held == [False]
    assert eph.read(tmp_path, name)["review_comment"]["state"] == "posted"


@pytest.mark.parametrize("fields, reason", [
    ({"pr": 8}, "pr is not the one bound at launch"),
    ({"repo": "example/other"}, "repo is not the one bound at launch"),
    ({"forge": "github"}, "not a Forgejo job"),
    ({"job": "task"}, "not a review job"),
    ({"review_comment": {**GOOD, "head": "e" * 40}}, "head is not the one bound at launch"),
    ({"review_comment": {**GOOD, "summary": 7}}, "malformed entry"),
])
def test_a_record_that_goes_wrong_while_the_body_is_built_is_refused(
        tmp_path, monkeypatch, quiet_items, fields, reason):
    name = _job(tmp_path)["name"]
    cli._spawn_queue_review_comment(tmp_path, name, "approve", HEAD, "1. sound")
    ran = _while_rendering(monkeypatch, lambda: _change(tmp_path, name, **fields))
    _refused_once(tmp_path, name, Forge(), reason)
    assert ran


def test_a_target_removed_while_the_body_is_built_is_refused(tmp_path, monkeypatch, quiet_items):
    name = _job(tmp_path)["name"]
    cli._spawn_queue_review_comment(tmp_path, name, "approve", HEAD, "1. sound")
    ran = _while_rendering(monkeypatch, lambda: eph.review_target_path(tmp_path, name).unlink())
    _refused_once(tmp_path, name, Forge(), "no pull request was bound at launch")
    assert ran


@pytest.mark.parametrize("change", ["summary", "verdict", "item", "target"])
def test_a_body_built_from_an_older_record_is_not_sent(tmp_path, monkeypatch, quiet_items, change):
    """Still valid, but not what the body says or where it was to go: nothing
    is sent, the entry stays queued and the next pass posts the current one."""
    name = _job(tmp_path)["name"]
    cli._spawn_queue_review_comment(tmp_path, name, "approve", HEAD, "1. sound it-2")

    def act():
        if change == "item":
            _change(tmp_path, name, item="it-2")
        elif change == "target":
            _change(tmp_path, name, pr=8)
            eph.bind_review_target(tmp_path, dict(name=name, forge="forgejo",
                                                  repo="example/project", pr=8, head=HEAD))
        else:
            _change(tmp_path, name, review_comment={
                **GOOD, change: {"summary": "2. broken", "verdict": "request-changes"}[change]})
    ran = _while_rendering(monkeypatch, act)
    forge = Forge()
    problems = _drain(tmp_path, forge)
    assert ran and forge.calls == []
    assert problems == [f"{name}: {cli.REVIEW_COMMENT_CHANGED}"]
    # Not settled, so nothing goes to the item yet.
    assert quiet_items == []
    rec = eph.read(tmp_path, name)
    entry = rec["review_comment"]
    assert entry["state"] == "queued"
    assert _drain(tmp_path, forge) == [] and len(forge.calls) == 2
    assert forge.calls[0] == (
        f"repos/example/project/issues/{rec['pr']}/comments",
        {"body": cli._public_review_body(rec, entry["verdict"], HEAD, entry["summary"])})


def test_an_entry_another_pass_took_while_the_body_is_built_is_not_sent_twice(
        tmp_path, monkeypatch, quiet_items):
    name = _job(tmp_path)["name"]
    cli._spawn_queue_review_comment(tmp_path, name, "approve", HEAD, "1. sound")
    forge = Forge()

    def other_pass():
        # Fail here: a second pass would wait for this lock for ever.
        if eph.lock_held(tmp_path):
            pytest.fail("the ledger is locked while the body is built")
        _drain(tmp_path, forge)
    ran = _while_rendering(monkeypatch, other_pass)
    assert _drain(tmp_path, forge) == []
    assert ran and len(forge.calls) == 2, "one post and its read back"
    assert eph.read(tmp_path, name)["review_comment"]["state"] == "posted"


def test_a_change_the_body_does_not_use_is_kept_and_does_not_delay_the_post(
        tmp_path, monkeypatch, quiet_items):
    name = _job(tmp_path)["name"]
    cli._spawn_queue_review_comment(tmp_path, name, "approve", HEAD, "1. sound")
    ran = _while_rendering(monkeypatch, lambda: _change(tmp_path, name, last_reap_at=5.0))
    assert _drain(tmp_path, Forge()) == []
    stored = eph.read(tmp_path, name)
    assert ran and stored["review_comment"]["state"] == "posted" and stored["last_reap_at"] == 5.0


def test_a_mailbox_approve_whose_record_changes_meanwhile_runs_no_landing_step(
        tmp_path, monkeypatch, quiet_items):
    reap = Reap(tmp_path, monkeypatch, "approve")
    monkeypatch.setattr(cli, "_spawn_post_queued_review_comments", lambda *a, **k: [])
    ran = _while_rendering(monkeypatch, lambda: _change(
        tmp_path, reap.rec["name"], review_comment={**GOOD, "summary": "2."}))
    ending = reap.run()
    assert ran and reap.order == []
    assert cli.REVIEW_COMMENT_CHANGED in ending[3] and cli.REVIEW_COMMENT_LANDING_HELD in ending[3]


@pytest.mark.parametrize("fail", [False, True])
def test_scoped_comment_replay_across_jobs(tmp_path, quiet_items, fail):
    from shantytown import review_scope as scope
    forge = Forge(fail=OSError("timeout") if fail else None)
    summary = "\n".join(["REQUEST CHANGES", scope.IN, "1. Fix save | loses data",
                         "2. Restore it-1 | missing file", scope.OUT,
                         "3. Private suggestion | later", "Private note"])
    for name in ("eph-review-abc123", "eph-review-def456"):
        _job(tmp_path, name, review_scope="save")
        cli._spawn_queue_review_comment(tmp_path, name, "request-changes", HEAD, summary)
        _drain(tmp_path, forge)
        entry = eph.read(tmp_path, name)["review_comment"]
        assert entry["state"] == ("unknown" if fail else "posted")
        if not fail:
            assert entry["id"] == 41
    posts = [payload["body"] for _, payload in forge.calls if payload]
    assert len(posts) == 1
    assert posts[0].startswith(f"REQUEST CHANGES at head {HEAD}\n")
    assert "Fix save" in posts[0] and "Restore [redacted]" in posts[0]
    assert "Private" not in posts[0] and scope.OUT not in posts[0]


def test_scoped_approval_receipt_and_uncertain_blockers():
    from shantytown import review_scope as scope
    rec = {"review_scope": "save"}
    summary = f"APPROVE\n{scope.IN}\n{scope.OUT}\nOptional note"
    assert cli._public_review_body(rec, "approve", HEAD, summary) == (
        f"APPROVE at head {HEAD}\n\nIndependent review by st.\n")
    broken = f"REQUEST CHANGES\n{scope.IN}\npossible loss\n{scope.OUT}\nCheck files"
    assert broken in cli._public_review_body(rec, "request-changes", HEAD, broken)
    legacy = f"REQUEST CHANGES\n{scope.IN}\n1. Save | loss\n{scope.OUT}\nCheck files"
    assert legacy in cli._public_review_body({}, "request-changes", HEAD, legacy)


@pytest.mark.parametrize("verified", [True, False])
def test_optional_filing_after_landing_is_private(tmp_path, monkeypatch, quiet_items, verified):
    from shantytown import job_launch, job_review, review_scope as scope
    reap = Reap(tmp_path, monkeypatch, "approve")
    reap.rec.update(review_scope="Save edits", head=HEAD)
    eph.write(tmp_path, reap.rec)
    reap.result["summary"] = (f"APPROVE\n{scope.IN}\n{scope.OUT}\n"
                              "1. [P3 low-risk] Private finding | Cosmetic. Check label.")
    spec = dict(uid=1, principal=reap.rec["name"], request=reap.rec, review=reap.rec)
    monkeypatch.setattr(job_launch, "load", lambda name: (spec, "s"))
    monkeypatch.setattr(job_review, "confirmed", lambda *a: verified)

    def unavailable(_):
        reap.order.append("filing")
        raise PermissionError
    monkeypatch.setattr(cli, "_tracker", unavailable)
    # The same pass reads the board for waiting branches; only the filing is under test.
    monkeypatch.setattr("shantytown.unmerged_branches.sweep", lambda *a, **k: [])
    ending = reap.run()
    if verified:
        assert reap.order[-2:] == ["_spawn_land_approval", "filing"]
        assert "Private finding" not in reap.forge.body
        assert ending[2] == "approve" and "Private finding" in ending[3]
        assert "auto-merge armed" in ending[3]
    else:
        assert ending[2] == "blocked" and not reap.order


@pytest.mark.parametrize("fail", [False, True])
def test_changed_public_blocker_across_jobs(tmp_path, quiet_items, fail):
    from shantytown import review_scope as scope
    forge = Forge(fail=OSError("timeout") if fail else None)
    for i, finding in enumerate(("save", "load", "save", "load")):
        name = f"eph-review-abc12{i}"
        summary = f"REQUEST CHANGES\n{scope.IN}\n1. Fix {finding} | loss\n{scope.OUT}\nPrivate {i}"
        _job(tmp_path, name, review_scope="save")
        cli._spawn_queue_review_comment(tmp_path, name, "request-changes", HEAD, summary)
        _drain(tmp_path, forge)
        entry = eph.read(tmp_path, name)["review_comment"]
        assert entry["state"] == ("unknown" if fail else "posted")
    posts = [payload["body"] for _, payload in forge.calls if payload]
    assert len(posts) == 2
    assert "Fix save" in posts[0] and "Fix load" in posts[1]
    assert all("Private" not in body for body in posts)
