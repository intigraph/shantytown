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


def _job(root, name="eph-review-abc123", **extra):
    rec = dict(name=name, job="review", state=eph.DONE, forge="forgejo",
               repo="example/project", pr=7, item="it-1", spawned_at=1.0, **extra)
    eph.write(root, rec)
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

def test_the_job_environment_lacks_the_controller_credential(tmp_path, monkeypatch):
    job_file = tmp_path / "job-token"
    job_file.write_text(JOB_TOKEN + "\n")
    controller_file = tmp_path / "controller-token"
    controller_file.write_text(CONTROLLER_TOKEN + "\n")
    tmp_path.joinpath("shantytown.toml").write_text(
        '[env]\nSHANTY_FORGE_URL = "https://forge.example"\n[ephemeral]\n'
        f'forge_token_ref = "file:{job_file}"\nforge_review_token_ref = "file:{controller_file}"\n')
    rec = dict(name="eph-review-abc123", repo="example/project", workspace=str(tmp_path))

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
                            "https://forge.example/example/project/pulls/7#issuecomment-41 (read back)")]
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
