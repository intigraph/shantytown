"""A hand-spawned review must be able to arm the PR it approves.

Two approvals stranded because the review job carried no head (only the
retired enqueue path pinned one) and the arm's outcome lived only in a
summary whose item comment failed to post.
"""
import pytest

from test_ephemeral import _st, store  # noqa: F401

from shantytown import cli, ephemeral as eph

HEAD = "a" * 40


def _pull(**over):
    info = dict(number=3, state="open", head=dict(sha=HEAD, repo={"full_name": "o/n"}),
                base=dict(ref="main", repo={"full_name": "o/n"}))
    info.update(over)
    return info


def _spawn_review(root, *extra):
    assert _st(root, "--ephemeral", "--job", "review", "--item", "it-1", "--harness", "claude",
               "--repo", "o/n", "--pr", "3", *extra) == cli.OK
    (rec,) = eph.records(root)
    return rec


def test_review_launched_without_head_pins_the_open_prs_head(store, monkeypatch):
    root = store[0]
    reads = []
    monkeypatch.setattr(cli, "_gh_json", lambda path: reads.append(path) or _pull())
    rec = _spawn_review(root)
    assert rec["head"] == HEAD
    assert rec["head_pin"] == "pinned from the open PR at launch"
    assert "repos/o/n/pulls/3" in reads


@pytest.mark.parametrize("info", [None, _pull(state="closed"), _pull(number=4),
                                  _pull(head=dict(sha="short")),
                                  _pull(base=dict(ref="main", repo={"full_name": "x/n"}))])
def test_unproved_pr_read_leaves_the_head_unpinned_and_says_so(store, monkeypatch, info):
    root = store[0]

    def read(path):
        if info is None:
            raise RuntimeError("offline")
        return info
    monkeypatch.setattr(cli, "_gh_json", read)
    rec = _spawn_review(root)
    assert rec["head"] is None
    assert rec["head_pin"].startswith("UNKNOWN: ")


def test_explicit_head_is_kept_without_a_forge_read(store, monkeypatch):
    root = store[0]
    monkeypatch.setattr(cli, "_gh_json", lambda path: pytest.fail("read " + path))
    rec = _spawn_review(root, "--head", "b" * 40)
    assert rec["head"] == "b" * 40 and "head_pin" not in rec


@pytest.mark.parametrize("armed", [True, False])
def test_approve_report_records_the_arm_outcome_in_the_job_record(store, monkeypatch, armed):
    from test_ephemeral import _attended_review
    root, job = _attended_review(store, monkeypatch)
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a: ("https://example.test/r", "posted"))
    monkeypatch.setattr(cli, "_spawn_write_verdict", lambda *a: ("", ""))

    def arm(*a, **k):
        if not armed:
            raise eph.Refused("non-author exact-head review job is unproved: "
                              "the PR has no recorded author agent")
        return "auto-merge", "armed at " + HEAD
    monkeypatch.setattr(cli, "_spawn_auto_merge", arm)
    _st(root, "--report", "--verdict", "approve", "--head", HEAD, "--summary", "reviewed")
    landing = eph.read(root, job["name"])["landing"]
    if armed:
        assert landing == {"state": "auto-merge", "head": HEAD, "receipt": "armed at " + HEAD}
    else:
        assert landing["state"] == "unproved" and landing["head"] == HEAD
        assert "no recorded author agent" in landing["error"]


@pytest.mark.parametrize("verdict", ["approve", "request-changes"])
def test_a_report_keeps_the_head_that_was_read_beside_the_launch_head(store, monkeypatch, verdict):
    """The pull request moved after the launch. A verdict counts at the head it names."""
    from test_ephemeral import _attended_review
    root, job = _attended_review(store, monkeypatch)
    for name, value in (("_spawn_post_review_comment", ("https://example.test/r", "posted")),
                        ("_spawn_write_verdict", ("", "")), ("_spawn_request_changes", ([], "")),
                        ("_spawn_auto_merge", ("auto-merge", "armed"))):
        monkeypatch.setattr(cli, name, lambda *a, _value=value, **k: _value)
    launched, read = eph.read(root, job["name"])["head"], "b" * 40
    assert launched != read
    _st(root, "--report", "--verdict", verdict, "--head", read, "--summary", "reviewed")
    rec = eph.read(root, job["name"])
    assert (rec["result"]["verdict"], rec["head"], rec["reviewed_head"]) == (verdict, launched, read)
    # The first result stands, and so does the head it was given for.
    _st(root, "--report", "--verdict", verdict, "--head", "d" * 40, "--summary", "again")
    assert eph.read(root, job["name"])["reviewed_head"] == read
