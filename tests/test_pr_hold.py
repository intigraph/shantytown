"""--hold: a pull request that must wait shows the label before a merge can be armed.

Every forge here is an in-memory fake; no test reaches a real one."""
import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from shantytown import hold_comment, cli, ephemeral as eph, pr_auto_merge, pr_hold, pr_preflight
from shantytown import publication_text, review_hold, task_checkpoint, task_publication as pub
from forge_fixtures import FORGEJO, GITHUB
from test_ephemeral import _rec, _st, _task, _two_slots, store  # noqa: F401 - fixture
from test_review_changes_binding import HEAD, JOB, ReviewForge
from test_task_checkpoint import git, source  # noqa: F401 - fixture
from test_task_publication import repair  # noqa: F401 - fixture

SUMMARY = "Finished the module change; focused tests pass."
TITLE = "fix(module): finish the change"
HOLD_LIST = (Path(__file__).resolve().parent.parent / pr_hold.LIST).read_text()
#: The changed paths of the pull request that was armed before anybody read it.
GUARD_CHANGE = ["shantytown/cli.py", "shantytown/provision.py", "shantytown/workspace_kit.py",
                "tests/test_job_reprovision_skills.py"]


class Forge:
    """One repository and at most one pull request, with every write in order.

    `faults`: label-call (refused), label-lost (applied, reply lost),
    label-ignored (acknowledged, never shown), create-lost."""
    base = "http://forge.example"

    def __init__(self, repo, branch, head, base_sha, *, forge="github", faults=(), exists=False):
        self.repo, self.branch, self.forge, self.faults = repo, branch, forge, set(faults)
        self.shas = {"main": base_sha, branch: head}
        self.log, self.pull = [], None
        self.comments = []
        self.events = []
        if exists:
            self._open(TITLE, False)

    def _open(self, title, draft):
        url = (f"https://github.com/{self.repo}/pull/7" if self.forge == GITHUB
               else f"{self.base}/{self.repo}/pulls/7")
        self.pull = dict(number=7, state="open", merged=False, draft=draft, title=title, body="b",
                         labels=[{"name": "keep"}], node_id="PR_node7", html_url=url,
                         head=dict(ref=self.branch, sha=self.shas[self.branch],
                                   repo={"full_name": self.repo}),
                         base=dict(ref="main", sha=self.shas["main"], repo={"full_name": self.repo}))

    @property
    def names(self):
        return [row["name"] for row in self.pull["labels"]]

    def armable(self):
        """Open, not a draft and without the label: a merge could be armed now."""
        return bool(self.pull) and not self.pull["draft"] and "hold" not in self.names

    def _write(self, kind):
        self.log.append((kind, self.armable()))

    def __call__(self, path, body=None, *, method=None, **_):
        tail = urlsplit(path).path.removeprefix(f"repos/{self.repo}").strip("/")
        if path == "user":
            return {"login": "writer"}
        if tail == ("issues/7/timeline" if self.forge == FORGEJO else "issues/7/events"):
            return self.events if "page=1" == path.split("&")[-1] else []
        if tail == "issues/7/comments":
            if body is None:
                return self.comments[:] if "page=1" == path.split("&")[-1] else []
            if "comment-refused" in self.faults:
                raise OSError()
            self._write("comment")
            row = dict(body, id=len(self.comments)+1, user={"login": "writer"},
                       created_at=datetime.now(timezone.utc).isoformat())
            if "comment-ignored" not in self.faults:
                self.comments.append(row)
            if "comment-lost" in self.faults:
                raise OSError()
            return row
        if body is None:
            return self._get(tail, path)
        if tail == "pulls":
            title = body["title"]
            self._open(title, body["draft"] if self.forge == GITHUB else title.startswith("WIP:"))
            self._write("create")
            if "create-lost" in self.faults:
                raise OSError("reply lost")
            return dict(self.pull)
        if tail == "issues/7/labels":
            assert method in (None, "POST")          # additive: never a replacement
            assert body == {"labels": ["hold" if self.forge == GITHUB else 41]}
            if "label-call" in self.faults:
                raise pr_preflight.GitHubError("POST", path, 1, 403, "forbidden")
            if "label-ignored" not in self.faults:
                self.pull["labels"].append({"name": "hold"})
                self.events.append(hold_event(self.forge, datetime.now(timezone.utc)))
            self._write("label")
            if "label-lost" in self.faults:
                raise OSError("reply lost")
            return self.pull["labels"]
        # Nothing marks a held pull request ready: a person does.
        raise AssertionError((path, method))

    def _get(self, tail, path):
        if tail == "":
            return dict(id=1, full_name=self.repo, visibility="private", private=True, internal=False)
        for prefix in ("git/ref/heads/", "branches/"):
            if tail.startswith(prefix):
                sha = self.shas[tail.removeprefix(prefix).replace("%2F", "/")]
                return {"object": {"sha": sha}} if self.forge == GITHUB else {"commit": {"id": sha}}
        if tail == "pulls/7":
            return json.loads(json.dumps(self.pull))
        first = parse_qs(urlsplit(path).query).get("page") == ["1"]
        if tail == "pulls":
            return [dict(self.pull)] if self.pull and first else []
        if tail == "labels":
            return [{"id": 41, "name": "hold"}] if first and "no-label" not in self.faults else []
        raise AssertionError(path)


class ForgejoForge(Forge, pr_preflight.ForgejoAPI):
    origin_hosts = frozenset({"git.example"})


@pytest.fixture
def ending(source, monkeypatch):  # noqa: F811
    """End a finished job DONE through real preflight and publication code."""
    root, ws, rec = source
    monkeypatch.setattr(publication_text, "policy", lambda: SimpleNamespace(
        publication_denylist={}, publication_item_prefix="", publication_public_forgejo_repos=()))
    monkeypatch.setattr(publication_text, "check_push", lambda *a, **k: None)
    monkeypatch.setattr(publication_text, "item_checker", lambda: None)
    monkeypatch.setattr(pr_preflight, "record_authorship", lambda *a, **k: "recorded")

    def write(name, text):
        (ws / name).parent.mkdir(parents=True, exist_ok=True)
        (ws / name).write_text(text)

    def end(*, forge="github", faults=(), hold=True, details=None, verdict="done", listed=None,
            files=("module.py",), before=lambda: None):
        if listed is not None:
            write(pr_hold.LIST, listed)
            git(ws, "add", "-A")
            git(ws, "commit", "-qm", "chore: base")
            rec["worktree_base_sha"] = git(ws, "rev-parse", "HEAD")
        for name in files:
            write(name, "finished\n")
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", TITLE)
        before()
        head, branch = git(ws, "rev-parse", "HEAD"), f"wt/{rec['name']}"
        rec.update(item="project-new", forge=forge, hold_source=pr_hold.launch_source(hold, details))
        if hold:
            rec["hold"] = True
            if details:
                rec["hold_details"] = details
        eph.write(root, rec)
        fake = (Forge if forge == GITHUB else ForgejoForge)(
            rec["repo"], branch, head, rec["worktree_base_sha"], forge=forge, faults=faults)
        origin = f"https://{'github.com' if forge == GITHUB else 'git.example'}/{rec['repo']}.git"
        real = pr_preflight.git

        def read_git(tree, *args):
            if args[0] == "remote":
                return origin
            if args[0] == "fetch":
                return ""
            if args[:2] == ("rev-parse", "FETCH_HEAD^{commit}"):
                return rec["worktree_base_sha"]
            assert args[0] != "push"
            return real(tree, *args)

        monkeypatch.setattr(pr_preflight, "git", read_git)
        monkeypatch.setattr(task_checkpoint, "push_branch", lambda record, at, **k: record.update(
            branch_checkpoint=dict(repo=record["repo"], branch=branch, head=at)))
        note = task_checkpoint.preserve(root, rec, api=fake, verdict=verdict, summary=SUMMARY)
        return fake, note, eph.read(root, rec["name"])

    return end


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_the_label_is_read_back_before_a_merge_can_be_armed(ending, forge):
    fake, note, rec = ending(forge=forge)
    assert fake.log == [("create", False), ("label", False), ("comment", False)]
    assert fake.names == ["keep", "hold"] and fake.pull["draft"] is True
    assert fake.pull["title"] == (TITLE if forge == GITHUB else "WIP: " + TITLE)
    assert rec["end_publication"]["hold"] == {"set": True, "draft": True, "event": 1, "actor": "writer"}
    assert "hold label set and read back; the PR is a draft until a person" in note, note


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_without_the_option_the_same_ending_opens_ready_and_unlabelled(ending, forge):
    """The control: the fake does show an armable pull request when nothing holds it."""
    fake, note, rec = ending(forge=forge, hold=False)
    assert fake.log == [("create", True)]
    assert fake.names == ["keep"] and "hold" not in note
    assert "hold" not in rec["end_publication"] and "hold" not in rec["publication"]


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("fault", ["label-call", "label-ignored"])
def test_an_unproven_label_leaves_a_draft_and_says_so(ending, forge, fault):
    fake, note, rec = ending(forge=forge, faults=[fault])
    assert fake.pull["draft"] is True and not fake.armable()
    assert "HOLD LABEL NOT PROVEN" in note and "the PR stays a draft" in note
    assert rec["pr"] == 7 and rec["end_publication"]["hold"]["set"] is False


def test_a_forgejo_repository_without_the_label_leaves_a_draft(ending):
    fake, note, _ = ending(forge="forgejo", faults=["no-label"])
    assert fake.pull["draft"] is True and "the repository has no 'hold' label" in note


def test_a_lost_label_reply_is_settled_by_the_read_back(ending):
    fake, note, _ = ending(faults=["label-lost"])
    assert fake.pull["draft"] is True and "hold" in fake.names
    assert "NOT PROVEN" not in note


def test_a_lost_create_reply_never_leaves_an_unheld_ready_pr(ending):
    fake, note, _ = ending(faults=["create-lost"])
    assert not any(armable for _, armable in fake.log)
    assert fake.names == ["keep", "hold"] or "HOLD LABEL NOT PROVEN" in note


# --- a changed file on the repository's list ------------------------------------

@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_a_guard_change_opens_as_a_held_draft_without_being_asked(ending, forge):
    fake, note, rec = ending(forge=forge, hold=False, listed=HOLD_LIST, files=GUARD_CHANGE)
    assert fake.log == [("create", False), ("label", False), ("comment", False)]
    assert fake.names == ["keep", "hold"] and fake.pull["draft"] is True
    assert "changes shantytown/provision.py and 1 more, listed in .github/hold-paths.txt" in note
    assert rec["publication"]["hold"]["set"] is True


@pytest.mark.parametrize("forge", ["github", "forgejo"])
@pytest.mark.parametrize("fault", ["ready", "labels", "unreadable", "outcome"])
def test_protected_hold_must_survive_controller_readback(ending, monkeypatch, forge, fault):
    run = pr_preflight.run

    def changed_after_settlement(*args, **kwargs):
        result = run(*args, **kwargs)
        assert result["hold"]["set"] and result["hold"]["draft"]
        fake = kwargs["api"]
        if fault == "ready":
            fake.pull.update(draft=False, title=TITLE)
        elif fault == "labels":
            fake.pull.pop("labels")
        elif fault == "unreadable":
            def unavailable(*args):
                raise OSError("read failed")
            fake._get = unavailable
        else:
            result.pop("hold")
        return result

    monkeypatch.setattr(pr_preflight, "run", changed_after_settlement)
    fake, note, rec = ending(forge=forge, hold=False, listed=HOLD_LIST, files=GUARD_CHANGE)
    assert rec["hold_source"] == "review-policy"
    assert len(fake.comments) == len(fake.events) == 1
    assert rec["end_publication"]["hold"]["set"] is False
    assert "label set and read back" not in note
    if fault == "ready":
        assert "HOLD INCOMPLETE" in note and "OPEN AND NOT HELD" not in note


def test_an_unlisted_change_opens_ready_as_before(ending):
    """The control for the test above: the same list, other files."""
    fake, note, rec = ending(hold=False, listed=HOLD_LIST, files=["docs/a.md", "shantytown/cli.py"])
    assert fake.log == [("create", True)] and fake.names == ["keep"]
    assert "hold" not in note and "hold" not in rec["publication"]


@pytest.mark.parametrize("fault", ["label-call", "label-ignored"])
def test_a_guard_change_whose_label_fails_stays_a_draft(ending, fault):
    fake, note, rec = ending(hold=False, listed=HOLD_LIST, files=GUARD_CHANGE, faults=[fault])
    assert not any(armable for _, armable in fake.log) and fake.pull["draft"] is True
    assert "HOLD LABEL NOT PROVEN" in note and rec["end_publication"]["hold"]["set"] is False


def test_a_change_cannot_take_itself_off_the_list(ending):
    fake, note, _ = ending(hold=False, listed=HOLD_LIST, files=[pr_hold.LIST, *GUARD_CHANGE])
    assert "hold" in fake.names and fake.pull["draft"] is True
    assert "changes .github/hold-paths.txt" in note


@pytest.mark.parametrize("listed", ["", "# only a comment\n"])
def test_a_list_that_cannot_be_used_holds_the_pull_request(ending, listed):
    fake, note, _ = ending(hold=False, listed=listed, files=["docs/a.md"])
    assert "hold" in fake.names and fake.pull["draft"] is True
    assert "could not be used" in note


def test_a_matcher_that_fails_holds_the_pull_request(ending, monkeypatch):
    def broken(*_a):
        raise OSError("no git")
    fake, note, _ = ending(hold=False, listed=HOLD_LIST, files=["docs/a.md"],
                           before=lambda: monkeypatch.setattr(pr_hold, "_matching", broken))
    assert "hold" in fake.names and "could not be used (OSError: no git)" in note


def test_the_list_is_read_with_the_rules_of_gitignore(tmp_path, monkeypatch):
    # An inherited GIT_DIR, as in a git hook, must not send the matcher elsewhere.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    files = ["a/x_auth.py", "a/b/x_auth.py", "guards/deep/one", "keep.py", ":(top)odd", "-n"]
    assert pr_hold._matching("/a/*_auth.py\nguards/\n# keep.py\n", files) == [
        "a/x_auth.py", "guards/deep/one"]
    assert pr_hold._matching("*\n!keep.py\n", files) == [f for f in files if f != "keep.py"]


# --- the verdict of a job whose hold failed --------------------------------------

@pytest.mark.parametrize("held,verdict", [
    ({"set": False, "draft": True, "reason": "forbidden"}, "blocked"),
    ({"set": True, "draft": True}, "done"),
    (None, "done"),
])
def test_an_unproven_hold_turns_done_into_blocked(tmp_path, monkeypatch, held, verdict):
    rec = _rec(tmp_path, repo="o/n", workspace=str(tmp_path))

    def preserve(_root, current, **_k):
        current["end_publication"] = {"state": "published", "pr": 7, **({"hold": held} if held else {})}
        return "end publication: published"
    monkeypatch.setattr(task_checkpoint, "preserve", preserve)
    ended, _problems = eph.finish(tmp_path, rec["name"], "done", SUMMARY, "report", now=5,
                                  persist_event=lambda *a, **k: "event", comment=lambda *a, **k: None,
                                  schedule_teardown=lambda name: None)
    assert ended["result"]["verdict"] == verdict
    said = ended["result"]["summary"]
    assert said.startswith("BLOCKED: HOLD LABEL NOT PROVEN (forbidden)") is (verdict == "blocked")
    assert SUMMARY in said


def test_an_open_unheld_pr_is_named_loudly():
    """A forge that ignored the draft request is reported as what it is."""
    text = pr_hold.line({"set": False, "draft": False, "reason": "x"})
    assert "OPEN AND NOT HELD" in text
    assert "treat the PR as NOT HELD" in pr_hold.line({"set": False, "draft": None})
    assert pr_hold.line(None) == ""


# --- an existing pull request ---------------------------------------------------

@pytest.fixture
def existing(repair, monkeypatch):  # noqa: F811
    rec, head, info, run, calls, remote, base = repair
    rec["hold"] = True
    order = []
    monkeypatch.setattr(pr_auto_merge, "disarm", lambda *a, **k: order.append("disarm") or ("unarmed", ""))
    info["labels"] = [{"name": "keep"}]

    comments = Forge("o/n", "branch", head, base)

    def gh(path, body=None, **_):
        if path == "user" or "/comments" in path or "/events?" in path:
            return comments(path, body)
        if body is None:
            return json.loads(json.dumps(info))
        assert path == "repos/o/n/issues/7/labels" and body == {"labels": ["hold"]}
        order.append("label")
        if "refuse" in order:
            raise OSError("forbidden")
        if "ignore" not in order:
            info["labels"].append({"name": "hold"})
            comments.events.append(hold_event("github", datetime.now(timezone.utc)))
        return info["labels"]

    def push(*args):
        if args[2] == "push":
            order.append("push")
        return run(*args)

    return SimpleNamespace(rec=rec, head=head, info=info, gh=gh, git=push, order=order, forge=comments)


def test_existing_pr_is_labelled_and_disarmed_before_the_push(existing):
    result = pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert existing.order == ["label", "disarm", "push"]
    assert result["hold"] == {"set": True, "event": 1, "actor": "writer"}
    assert len(existing.forge.comments) == 1
    assert existing.info["labels"] == [{"name": "keep"}, {"name": "hold"}]


def test_an_armed_merge_is_withdrawn_even_when_the_head_is_already_published(existing):
    """An armed merge does not read labels again, and no head move disarms it here."""
    assert existing.git("-C", existing.rec["workspace"], "push", "origin",
                        f"{existing.head}:feature/fix").returncode == 0
    existing.info["head"]["sha"] = existing.rec["publication_binding"]["head"] = existing.head
    existing.order.clear()
    pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert existing.order[:2] == ["label", "disarm"]


def test_existing_label_is_not_written_again(existing):
    existing.info["labels"].append({"name": "hold"})
    pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert existing.order == ["disarm", "push"]


@pytest.mark.parametrize("fault", ["refuse", "ignore"])
def test_existing_pr_without_a_proven_label_gets_no_push(existing, fault):
    existing.order.append(fault)
    with pytest.raises(eph.Refused, match="PR #7 is NOT HELD.*nothing was pushed"):
        pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert "push" not in existing.order


def test_existing_pr_without_the_option_gets_no_label(existing):
    del existing.rec["hold"]
    result = pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert existing.order == ["disarm", "push"] and "hold" not in result


@pytest.mark.parametrize("listed,order", [(True, ["label", "disarm", "push"]), (False, ["disarm", "push"])])
def test_a_listed_file_added_after_the_job_opened_its_pr_is_held(existing, listed, order):
    rec, ws = existing.rec, existing.rec["workspace"]
    del rec["hold"]
    branch = f"wt/{rec['name']}"

    def commit(name, text):
        Path(ws, name).parent.mkdir(parents=True, exist_ok=True)
        Path(ws, name).write_text(text)
        git(ws, "add", "-A")
        git(ws, "commit", "-qm", "fix: next")
        return git(ws, "rev-parse", "HEAD")

    git(ws, "switch", "-q", "main")
    commit(pr_hold.LIST, HOLD_LIST)
    git(ws, "push", "-q", "origin", "main")
    git(ws, "switch", "-q", branch)
    git(ws, "push", "-q", "origin", branch)
    existing.info["head"].update(ref=branch, sha=existing.head)
    rec["publication_binding"].update(branch=branch, head=existing.head)
    head = commit("shantytown/workspace_kit.py" if listed else "docs/a.md", "x")
    result = pub.publish(rec, head, gh=existing.gh, git=existing.git)
    assert existing.order == order and ("hold" in result) is listed


@pytest.mark.parametrize("fault", [None, "refuse"])
def test_a_blocked_ending_still_holds_its_existing_pr(existing, tmp_path, fault):
    if fault:
        existing.order.append(fault)
    rec = {**existing.rec, "item": "it-1", "worktree_base_sha": "0" * 40, "spawned_at": 1}
    eph.write(tmp_path, rec)
    note = task_checkpoint.preserve(tmp_path, rec, api=existing.gh, verdict="blocked")
    assert "push" not in existing.order
    if fault:
        assert "HOLD LABEL NOT PROVEN" in note and "disarm" not in existing.order
    else:
        assert existing.order == ["label", "disarm"] and "hold label set and read back" in note


# --- a review's own hold on the same pull request --------------------------------

@pytest.fixture
def reviewed(existing, tmp_path):
    """One pull request that a --hold job and a review job both act on."""
    f = ReviewForge()
    rec = {**existing.rec, "item": "it-1", "worktree_base_sha": "0" * 40, "spawned_at": 1}
    eph.write(tmp_path, rec)

    def api(path, body=None, **_):
        if body is None:
            return f.gh(path)
        done = f.run(["gh", "api", "-X", "POST", path, "--input", "-"], input=json.dumps(body))
        return json.loads(done.stdout)

    def refuse():
        _notes, problem = cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=f.gh, run=f.run,
                                                     root=tmp_path)
        assert problem == "" and names() == ["hold"]
        f.node["autoMergeRequest"] = None

    def approve():
        """The two steps of an approve report: release st's hold, then arm."""
        notes, problem = cli._spawn_release_own_hold(tmp_path, JOB, HEAD, gh=f.gh, run=f.run)
        f.reviews.clear()                       # st's own change request, dismissed on approve
        try:
            pr_auto_merge.arm("o/n", 7, HEAD, gh=f.gh, run=f.run, verdict={"approved": True})
        except eph.Refused as error:
            assert "merge hold" in str(error)
        return " ".join([*notes, problem])

    def names():
        return [row["name"] for row in f.info["labels"]]

    return SimpleNamespace(
        root=tmp_path, rec=rec, names=names, refuse=refuse, approve=approve,
        end=lambda: task_checkpoint.preserve(tmp_path, rec, api=api, verdict="blocked"),
        armed=lambda: any("--auto" in argv for argv in f.calls),
        record=lambda: review_hold.read_record(tmp_path, "o/n", 7),
        path=review_hold._path(tmp_path, "o/n", 7))


def test_review_hold_then_hold_then_approve_keeps_the_label(reviewed):
    reviewed.refuse()
    note = reviewed.end()
    assert "--hold took over the hold that review" in note and reviewed.record() is None
    # The takeover itself must hold, not the ledger row, which is archived later.
    eph.record_path(reviewed.root, reviewed.rec["name"]).unlink()
    reviewed.approve()
    assert reviewed.names() == ["hold"] and not reviewed.armed()


def test_hold_then_review_hold_then_approve_keeps_the_label(reviewed):
    assert "hold label set and read back" in reviewed.end()
    reviewed.refuse()
    assert reviewed.record() is None
    reviewed.approve()
    assert reviewed.names() == ["hold"] and not reviewed.armed()


def test_an_approve_while_the_hold_job_still_runs_keeps_the_label(reviewed):
    """A sandboxed job cannot write the ledger, so its takeover waits for its ending."""
    reviewed.refuse()
    assert "was launched with --hold and took it over" in reviewed.approve()
    assert reviewed.names() == ["hold"] and not reviewed.armed()
    assert reviewed.record() is None


def test_without_the_option_the_same_approve_removes_the_review_hold_and_arms(reviewed):
    """The control: only --hold keeps the label in the tests above."""
    del reviewed.rec["hold"]
    eph.write(reviewed.root, reviewed.rec)
    reviewed.refuse()
    assert "took over" not in reviewed.end()
    reviewed.approve()
    assert reviewed.names() == [] and reviewed.armed()


def test_a_hold_job_that_ended_before_the_review_hold_does_not_claim_it(reviewed):
    """Its hold was lifted since, or st would not have had to set the label again."""
    eph.write(reviewed.root, {**reviewed.rec, "state": eph.DONE, "ended_at": 2})
    reviewed.refuse()
    reviewed.approve()
    assert reviewed.names() == [] and reviewed.armed()


def test_an_unreadable_review_record_keeps_the_hold_and_is_reported(reviewed):
    reviewed.refuse()
    reviewed.path.write_text("{ damaged")
    note = reviewed.end()
    assert "was unreadable" in note and "the hold stays" in note
    reviewed.approve()
    assert reviewed.names() == ["hold"] and not reviewed.armed()


def test_a_review_record_that_cannot_be_dropped_is_reported(reviewed, monkeypatch):
    def fail(*_a):
        raise PermissionError("read-only")
    reviewed.refuse()
    monkeypatch.setattr(review_hold, "_drop_record", fail)
    note = reviewed.end()
    assert "could not be dropped (PermissionError)" in note and str(reviewed.path) in note


# --- launch, queue, retry -------------------------------------------------------

def test_hold_reaches_the_record_the_prompt_and_the_list(store, monkeypatch, capsys):  # noqa: F811
    root, _panes, _launched = store
    _two_slots(root)
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _task(root, "it-1", "--hold") == cli.OK
    assert _task(root, "it-2") == cli.OK
    held, plain = sorted(eph.live(root), key=lambda r: r["item"])
    assert held["hold"] is True and "hold" not in plain
    assert held["hold_source"] == "manual"
    assert plain["hold_source"] == "review-policy"
    assert "MERGE HOLD: st sets the hold label" in eph.prompt(held)
    assert "MERGE HOLD" not in eph.prompt(plain)
    assert "requires manual clearance after review" in capsys.readouterr().out
    assert _st(root, "--list") == cli.OK
    rows = {line.split()[2]: line for line in capsys.readouterr().out.splitlines() if "eph-task-" in line}
    assert " · hold" in rows["it-1"] and " · hold" not in rows["it-2"]


@pytest.mark.parametrize("title,description,extra,held", [
    ("t", "The change is small.\nThe pull request opens with hold.", [], True),
    ("t", "x" * 5000 + " Opens  with\nhold", [], True),       # past the prompt's cut
    ("t", "d", ["--summary", "Do it; it opens with hold", "--no-read-only"], True),
    ("t", "It opens with a holding page.", [], False),
    ("t", "It opens with hold.", ["--no-pr"], False),
])
def test_the_item_or_the_brief_can_ask_for_the_hold(store, monkeypatch, title, description, extra, held):  # noqa: F811
    root, _panes, _launched = store
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    real = cli._spawn_item_context

    def read(a, item):
        text = real(a, item)
        a._spawn_item_snapshot = SimpleNamespace(id=item, title=title, description=description,
                                                 issue_type="task", status="open", assignee=None,
                                                 priority=1, labels=(), revision=1)
        return text
    monkeypatch.setattr(cli, "_spawn_item_context", read)
    assert _task(root, "it-1", *extra) == cli.OK
    (rec,) = eph.live(root)
    assert (rec.get("hold") is True) is held


def test_a_queued_ticket_keeps_the_hold(store, monkeypatch, capsys):  # noqa: F811
    root, _panes, launched = store
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _task(root, "it-1") == cli.OK
    assert _task(root, "it-2", "--hold") == cli.OK
    (ticket,) = eph.tickets(root)
    assert ticket["hold"] is True
    assert eph.render_tickets([ticket], 0)[0].endswith("  hold")
    _two_slots(root)
    assert _st(root, "--drain") == cli.OK
    assert len(launched) == 2 and eph.tickets(root) == []
    assert {r["item"]: r.get("hold") for r in eph.live(root)} == {"it-1": None, "it-2": True}


def test_a_retry_keeps_the_hold(store, monkeypatch):  # noqa: F811
    root, _panes, _launched = store
    _two_slots(root)
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _task(root, "it-1", "--hold") == cli.OK
    (first,) = eph.live(root)
    assert _st(root, "--retry", first["name"]) == cli.OK
    (second,) = [r for r in eph.live(root) if r["name"] != first["name"]]
    assert second["hold"] is True


def test_requeued_launches_keep_the_hold(store, monkeypatch):  # noqa: F811
    """A usage-limit requeue and a busy-admission requeue build their own tickets."""
    root, _panes, _launched = store
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _task(root, "it-1", "--hold") == cli.OK
    (rec,) = eph.live(root)
    assert eph._usage_ticket({**rec, "ended_at": 1})["hold"] is True
    assert "hold" not in eph._usage_ticket({**rec, "ended_at": 1, "hold": None})


@pytest.mark.parametrize("args,why", [
    (["--ephemeral", "--job", "task", "--no-pr"], "conflicts with --no-pr"),
    (["--ephemeral", "--job", "review", "--pr", "7"], "only to --job task"),
    (["--publish", "--head", "a" * 40], "belongs to the launch"),
])
def test_hold_is_refused_where_it_cannot_be_kept(store, capsys, args, why):  # noqa: F811
    root, _panes, launched = store
    target = [] if "--publish" in args else ["--repo", "o/n", "--item", "it-1"]
    assert _st(root, *args, *target, "--hold") == cli.REFUSED
    assert why in capsys.readouterr().err
    assert launched == [] and eph.records(root) == []


def test_a_protected_job_cannot_promise_a_hold():
    assert "not supported for a protected job" in pr_hold.refusal("task", unattended=True)
    assert pr_hold.refusal("task") == ""


@pytest.mark.parametrize("held", [True, False])
def test_repo_pr_takes_the_hold_from_the_job_record(tmp_path, monkeypatch, capsys, held):
    seen = {}
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-abc123")
    monkeypatch.setattr(eph, "read", lambda root, name: {"name": name, "hold": held})
    monkeypatch.setattr(pr_preflight, "run", lambda *a, **k: seen.update(k) or {})
    args = SimpleNamespace(body_file=None, dispositions_file=None, checkout=tmp_path, repository="o/n",
                           base="main", bead="it-1", title="t", bead_family=[], create=True,
                           draft=False, dry_run=False, root=tmp_path)
    assert pr_preflight.command(args) == 0
    assert seen.get("hold", False) is held and seen["hold_paths"] is True


def test_repo_pr_refuses_when_the_job_record_is_unreadable(tmp_path, monkeypatch, capsys):
    def unreadable(root, name):
        raise ValueError("corrupt")
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-abc123")
    monkeypatch.setattr(eph, "read", unreadable)
    monkeypatch.setattr(pr_preflight, "run", lambda *a, **k: pytest.fail("opened a PR"))
    assert pr_preflight.command(SimpleNamespace(create=True, root=tmp_path)) == 2
    assert "must be held" in capsys.readouterr().err


def test_repo_pr_says_when_a_job_name_has_no_ledger_record(tmp_path, monkeypatch, capsys):
    seen = []
    monkeypatch.setenv("SHANTY_AGENT", "eph-task-abc123")
    monkeypatch.setattr(pr_preflight, "run", lambda *a, **k: seen.append(k) or {})
    args = SimpleNamespace(body_file=None, dispositions_file=None, checkout=tmp_path, repository="o/n",
                           base="main", bead="it-1", title="t", bead_family=[], create=True,
                           draft=False, dry_run=False, root=tmp_path)
    assert pr_preflight.command(args) == 0
    assert len(seen) == 1 and "hold" not in seen[0]
    assert capsys.readouterr().err.count("no ledger record for job eph-task-abc123") == 1


@pytest.mark.parametrize("name", ["eph-test", "someone", ""])
def test_repo_pr_by_a_caller_that_is_no_job_is_unchanged(tmp_path, monkeypatch, name):
    """Only a real job has a record; any other caller opened its PR before --hold existed."""
    seen = []
    monkeypatch.setenv("SHANTY_AGENT", name)
    monkeypatch.setattr(pr_preflight, "run", lambda *a, **k: seen.append(k) or {})
    args = SimpleNamespace(body_file=None, dispositions_file=None, checkout=tmp_path, repository="o/n",
                           base="main", bead="it-1", title="t", bead_family=[], create=True,
                           draft=False, dry_run=False, root=tmp_path)
    assert pr_preflight.command(args) == 0
    assert len(seen) == 1 and "hold" not in seen[0]


def test_hold_details_survive_drain(store, monkeypatch):  # noqa: F811
    root, _, _ = store
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _task(root, "it-1") == cli.OK
    assert _task(root, "it-2", "--hold", "--hold-kind", "order", "--hold-reason",
                 "lands after the change below", "--hold-until", "example/widget#12") == cli.OK
    ticket, = eph.tickets(root)
    expected = {"kind": "order", "reason": "lands after the change below",
                "until": "example/widget#12"}
    assert ticket["hold_details"] == expected
    _two_slots(root)
    assert _st(root, "--drain") == cli.OK
    assert next(r for r in eph.live(root) if r["item"] == "it-2")["hold_details"] == expected


@pytest.mark.parametrize("kind,reason,until", [
    ("deployment", "needs approval", "example/widget#12"),
    ("order", "needs approval", "decision"),
    ("decision", "a" * 201, "decision"),
    ("decision", "first. second", "decision"),
    ("decision", "first\nsecond", "decision"),
    ("window", "needs approval", "2099-01-02T10:00Z"),
    ("order", "needs approval", "example/widget#0"),
    ("order", "needs approval", "item"),
])
def test_bad_hold_never_queues(store, monkeypatch, kind, reason, until):  # noqa: F811
    root, _, _ = store
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    assert _task(root, "it-1") == cli.OK
    assert _task(root, "it-2", "--hold", "--hold-kind", kind, "--hold-reason", reason,
                 "--hold-until", until) == cli.REFUSED
    assert not eph.tickets(root)


def parse_hold(body):
    def unique(pairs):
        assert len(dict(pairs)) == len(pairs)
        return dict(pairs)
    prefix, raw = body.splitlines()[0].split(" ", 1)
    assert prefix == "hold-v1"
    data = json.loads(raw, object_pairs_hook=unique)
    assert set(data) == {"owner", "kind", "reason", "until"}
    assert data["owner"] in {"lead", "author", "administrator"}
    assert 0 < len(data["reason"]) <= 200 and len(data["until"]) == 1
    return data


def test_order_example(ending):
    values = dict(kind="order", reason="lands after the change below", until="example/widget#12")
    fake, _, _ = ending(details=values)
    body = fake.comments[0]["body"]
    assert body == 'hold-v1 {"owner":"lead","kind":"order","reason":"lands after the change below","until":{"pr":"example/widget#12"}}'
    assert parse_hold(body)["until"] == {"pr": values["until"]}


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_default_comment_lost_reply(ending, forge):
    start = datetime.now(timezone.utc)
    fake, note, _ = ending(forge=forge, faults=["comment-lost"])
    row, = fake.comments
    data = parse_hold(row["body"])
    assert data["kind"] == "review" and data["reason"] == "requires manual clearance after review"
    posted = datetime.fromisoformat(row["created_at"])
    deadline = datetime.fromisoformat(data["until"]["time"])
    assert start + timedelta(hours=23, minutes=59) < deadline <= posted + timedelta(days=1)
    assert "missing" not in note


@pytest.mark.parametrize("fault", ["comment-refused", "comment-ignored"])
def test_missing_comment_keeps_label(ending, fault):
    fake, note, rec = ending(faults=[fault])
    assert "hold" in fake.names and "hold-v1 comment missing" in note
    assert rec["end_publication"]["hold"]["pending"]


def test_renew_comment_only_for_held_pr():
    fake = Forge("o/n", "branch", HEAD, HEAD, exists=True)
    values = dict(kind="decision", reason="needs a decision", until="decision")
    with pytest.raises(eph.Refused):
        hold_comment.renew(fake, "o/n", 7, values)
    fake.pull["labels"].append({"name": "hold"})
    fake.events.append(hold_event("github", datetime.now(timezone.utc)))
    body = hold_comment.renew(fake, "o/n", 7, values, dry_run=True)
    assert not fake.log and parse_hold(body)["until"] == {"decision": True}
    for _ in range(2):
        hold_comment.renew(fake, "o/n", 7, values)
    assert fake.log == [("comment", False)]


@pytest.mark.parametrize("forge", ["github", "forgejo"])
def test_retry_only_on_original_hold(ending, forge):
    fake, _, rec = ending(forge=forge, faults=["comment-refused"])
    pending = rec["end_publication"]["hold"]["pending"]
    fake.faults.clear()
    event = {"id": 10, "type": "label", "event": "labeled", "label": {"name": "hold"},
             "user": {"login": "writer"}, "actor": {"login": "writer"},
             "created_at": pending["since"]}

    def request(path, body=None):
        if "/events?" in path or "/timeline?" in path:
            return [event]
        return fake(path, body)

    assert hold_comment.retry_one(request, rec, pending) == "verified"
    assert hold_comment.retry_one(request, rec, pending) == "verified"
    assert len(fake.comments) == 1
    fake.comments.clear()
    event.update(user={"login": "other"}, actor={"login": "other"})
    assert hold_comment.retry_one(request, rec, pending) == "superseded"
    assert not fake.comments


@pytest.mark.parametrize("reason", ["hold-v1 comment missing", "head unreadable"])
def test_retry_ledger_clears_only_after_success(tmp_path, monkeypatch, reason):
    from contextlib import nullcontext
    pending = {"through": datetime.now(timezone.utc).isoformat()}
    rec = _rec(tmp_path, result={"verdict": "done"}, state=eph.DONE,
               end_publication={"hold": {"set": True, "pending": pending, "reason": reason}})
    monkeypatch.setattr(hold_comment, "retry_one", lambda *a: 1 / 0)
    assert hold_comment.retry(tmp_path, lambda rec: nullcontext(None))
    assert eph.read(tmp_path, rec["name"])["end_publication"]["hold"]["pending"] == pending
    monkeypatch.setattr(hold_comment, "retry_one", lambda *a: "verified")
    assert not hold_comment.retry(tmp_path, lambda rec: nullcontext(None))
    expected = {"set": True, "comment": "verified"}
    if reason == "head unreadable":
        expected["reason"] = reason
    assert eph.read(tmp_path, rec["name"])["end_publication"]["hold"] == expected


def test_hold_private_metadata_refused(store, monkeypatch):  # noqa: F811
    root, _, _ = store
    monkeypatch.setattr(publication_text, "policy", lambda: SimpleNamespace(
        publication_denylist={"private": "private"}, publication_item_prefix=""))
    for reason, until in [("private", "example/widget#12"), ("needs approval", "private/widget#12")]:
        with pytest.raises(eph.Refused, match="metadata"):
            hold_comment.details(SimpleNamespace(root=root, hold_kind="order", hold_until=until, hold_reason=reason))


def test_renew_command_dry_run(store, monkeypatch, capsys):  # noqa: F811
    root, _, _ = store
    fake = Forge("o/n", "branch", HEAD, HEAD, exists=True)
    fake.pull["labels"].append({"name": "hold"})
    fake.events.append(hold_event("github", datetime.now(timezone.utc)))
    monkeypatch.setattr(pr_preflight, "github", fake)
    assert cli.main(["--root", str(root), "repo", "pr", "o/n", "--renew-hold", "7",
                     "--hold-kind", "decision", "--hold-until", "decision",
                     "--hold-reason", "needs a decision", "--dry-run"]) == cli.OK
    assert not fake.log and parse_hold(capsys.readouterr().out)["kind"] == "decision"


def hold_event(forge, at, number=1, removed=False):
    row = dict(id=number, created_at=at.isoformat(), label={"name": "hold"})
    if forge == GITHUB:
        return dict(row, event="unlabeled" if removed else "labeled", actor={"login": "writer"})
    return dict(row, type="label", body="" if removed else "1", user={"login": "writer"})


@pytest.fixture
def renewal(monkeypatch):
    api = pr_preflight.ForgejoAPI("forge.example", environ={})
    monkeypatch.setattr("shantytown.forgejo_auth.token", lambda _: None)
    event = hold_event(FORGEJO, datetime.now(timezone.utc))
    replies = {"timeline": [[event], []], "comments": [[]]}

    def respond(request, timeout):
        assert request.method == "GET"
        url = urlsplit(request.full_url)
        endpoint = url.path.split("/")[-1]
        if endpoint == "7":
            value = {"draft": True, "labels": [{"name": "hold"}]}
        elif endpoint == "user":
            value = {"login": "writer"}
        else:
            query = parse_qs(url.query)
            assert query["limit"] == ["100"]
            value = replies[endpoint][int(query["page"][0]) - 1]
        if value is IncompleteRead:
            raise IncompleteRead(b"private")
        if value == 403:
            raise urllib.error.HTTPError(request.full_url, 403, "private", {}, None)
        if isinstance(value, bytes):
            return io.BytesIO(value)
        return io.BytesIO(json.dumps(value).encode())

    monkeypatch.setattr(pr_preflight.urllib.request, "build_opener",
                        lambda *_: SimpleNamespace(open=respond))

    def preview():
        values = dict(kind="decision", reason="needs a decision", until="decision")
        return hold_comment.renew(api, "private/project", 7, values, forge=FORGEJO, dry_run=True)

    return replies, preview


def test_forgejo_renew_empty_pages(renewal):
    replies, preview = renewal
    assert preview().endswith("would post")
    replies["timeline"] = [[]]
    with pytest.raises(eph.Refused, match="hold event unreadable"):
        preview()


@pytest.mark.parametrize("endpoint", ["timeline", "comments"])
@pytest.mark.parametrize("value,shape", [
    (IncompleteRead, "truncated"), ("private", "scalar"),
    (None, "null"), ({"private": 1}, "object"), (["private"] * 101, "oversized-list"),
    (b'[{"private":', "invalid-json"), (403, "http-403"),
])
def test_forgejo_renew_page_refusal(renewal, endpoint, value, shape):
    replies, preview = renewal
    replies[endpoint][-1] = value
    with pytest.raises(pr_preflight.Refused) as failure:
        preview()
    message = str(failure.value)
    assert f"endpoint={endpoint} page={len(replies[endpoint])} shape={shape}" in message
    assert "private" not in message + str(pr_preflight._github_detail(failure.value))
    assert len(message) < 200


@pytest.mark.parametrize("endpoint", ["timeline", "comments"])
def test_forgejo_renew_repeated_page(renewal, endpoint):
    replies, preview = renewal
    row = {"id": 1, "body": "private"}
    replies[endpoint] = [[row], [row]]
    with pytest.raises(pr_preflight.Refused, match=f"endpoint={endpoint} page=2 shape=repeated-list"):
        preview()


@pytest.fixture(params=["github", "forgejo"])
def held(request):
    forge = request.param
    fake = Forge("o/n", "branch", HEAD, HEAD, forge=forge, exists=True)
    fake.pull["labels"].append({"name": "hold"})
    at = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(microsecond=500000)
    fake.events.append(hold_event(forge, at))
    pending = dict(since=at.isoformat(), through=(at + timedelta(seconds=2)).isoformat())
    rec = dict(repo="o/n", forge=forge, end_publication={"pr": 7, "hold": {"pending": pending}})
    return fake, rec, pending, at


@pytest.mark.parametrize("replacement", [True, False])
def test_retry_rejects_removal_or_shared_login_replacement(held, replacement):
    fake, rec, pending, at = held
    fake.events.append(hold_event(fake.forge, at, 2, removed=True))
    if replacement:
        fake.events.append(hold_event(fake.forge, at + timedelta(seconds=1), 3))
    assert hold_comment.retry_one(fake, rec, pending) == "superseded"
    assert not fake.log


@pytest.mark.parametrize("association", ["NONE", "OWNER", "MEMBER", "COLLABORATOR"])
def test_retry_respects_trusted_comments(held, association):
    fake, rec, pending, at = held
    fake.comments.append(dict(id=1, user={"login": "other"}, author_association=association,
                              body="hold-v1 unreadable", created_at=at.isoformat()))
    calls = []

    def request(path, body=None):
        if path == "repos/o/n/collaborators/other/permission":
            calls.append(path)
            return {"permission": "none" if association == "NONE" else "write"}
        return fake(path, body)

    if association == "NONE":
        assert hold_comment.retry_one(request, rec, pending) == "verified"
        assert len(fake.comments) == 2
    else:
        assert hold_comment.retry_one(request, rec, pending) == "superseded"
        assert not fake.log
    assert len(calls) == int(fake.forge == FORGEJO)


@pytest.mark.parametrize("age", ["same-second", "previous", "overdue"])
def test_renew_current_interval(held, age):
    fake, _, _, at = held
    values = dict(kind="order", reason="waits for dependency", until="o/n#3")
    if age == "overdue":
        at -= timedelta(days=1)
        fake.events = [hold_event(fake.forge, at)]
    posted = at.replace(microsecond=0) - timedelta(seconds=int(age == "previous"))
    fake.comments.append(dict(id=1, user={"login": "writer"}, body=hold_comment.render(values, at),
                              created_at=posted.isoformat()))
    preview = hold_comment.renew(fake, "o/n", 7, values, forge=fake.forge, dry_run=True)
    assert not fake.log
    assert ("would skip" if age == "same-second" else "would post") in preview
    hold_comment.renew(fake, "o/n", 7, values, forge=fake.forge)
    assert len(fake.comments) == (1 if age == "same-second" else 2)


@pytest.mark.parametrize("deadline", ["through", "time", "live"])
def test_retry_expiry_before_forge_access(tmp_path, held, deadline):
    _, rec, pending, at = held
    if deadline == "through":
        pending["through"] = (at - timedelta(days=1)).isoformat()
    if deadline == "time":
        rec["hold_details"] = dict(hold_comment.DEFAULT, until=at.strftime("%Y-%m-%dT%H:%MZ"))
    job = _rec(tmp_path, result={"verdict": "done"}, state=eph.DONE, **rec)
    calls = []

    def offline(current):
        calls.append(current)
        raise OSError()

    problems = hold_comment.retry(tmp_path, offline)
    state = eph.read(tmp_path, job["name"])["end_publication"]["hold"]
    if deadline == "live":
        assert problems and calls and state["pending"] == pending
    else:
        assert not calls and not problems
        assert "pending" not in state and state["comment"] == "expired"


@pytest.mark.parametrize("push", [False, True])
def test_disarm_before_comment_timeout(existing, push):
    observed = []

    def request(path, body=None, **kwargs):
        if path == "user":
            observed.append(list(existing.order))
        if body and path.endswith("/comments"):
            raise TimeoutError()
        return existing.gh(path, body, **kwargs)

    if push:
        held = pub.publish(existing.rec, existing.head, gh=request, git=existing.git)["hold"]
    else:
        held = pr_hold.hold_existing(request, "o/n", 7)
    assert observed == [["label", "disarm"]]
    assert held["set"] and held["pending"]
    assert existing.order.count("push") == int(push)


@pytest.mark.parametrize("permission", ["none", "read", "write", "admin", "owner", "", None])
def test_forgejo_comment_permissions(permission):
    fake = Forge("o/n", "branch", HEAD, HEAD, forge="forgejo", exists=True)
    calls = []

    def request(path, body=None):
        if "/collaborators/" in path:
            calls.append(path)
            if permission is None:
                raise OSError()
            return {"permission": permission}
        return fake(path, body)

    for i, login in enumerate(["visitor", "writer", "Other", "other"]):
        fake.comments.append(dict(id=i, user={"login": login}, body="hold-v1 ?" if i else "hello",
                                  created_at=datetime.now(timezone.utc).isoformat()))
    row = hold_comment.newest(request, "repos/o/n/issues/7/comments", "writer", "forgejo")
    assert calls == ["repos/o/n/collaborators/Other/permission"]
    assert row["id"] == (1 if permission in ("read", "none") else 3)


@pytest.mark.parametrize("missing", [True, False])
def test_guard_hold_finish_and_reap(source, monkeypatch, missing):
    from contextlib import nullcontext
    root, ws, rec = source
    (ws / "module.py").write_text("finished\n")
    head = task_checkpoint.snapshot(rec)
    branch = f"wt/{rec['name']}"
    fake = Forge(rec["repo"], branch, head, HEAD, exists=True,
                 faults=["comment-refused"] if missing else [])
    fake.pull["draft"] = True
    held = pr_hold.settle_new(fake, rec["repo"], 7, forge="github", because="protected path")
    receipt = dict(repo=rec["repo"], pr=7, head=head, branch=branch, verified=True,
                   hold_missing=bool(held.get("pending")))
    eph.record_publication(root, rec["name"], receipt, ws)
    monkeypatch.setattr(eph, "run_end", lambda *a: None)
    monkeypatch.setattr(eph, "notify", lambda *a, **k: [])
    monkeypatch.setattr(task_checkpoint, "publish", lambda *a, **k: receipt)
    job, _ = eph.finish(root, rec["name"], "done", SUMMARY, "report",
                        persist_event=lambda **k: None, comment=lambda *a: None,
                        schedule_teardown=lambda *a: None, now=2)
    assert bool((job["end_publication"].get("hold") or {}).get("pending")) == missing
    fake.faults.clear()
    assert not hold_comment.retry(root, lambda rec: nullcontext(fake))
    assert len(fake.comments) == 1
    assert parse_hold(fake.comments[0]["body"])["kind"] == "review"


def test_comment_retry_preserves_disarm_error(tmp_path, monkeypatch):
    from contextlib import nullcontext
    fake = Forge("o/n", "branch", HEAD, HEAD, exists=True, faults=["comment-refused"])
    reads = []

    def request(path, body=None):
        if path.endswith("/pulls/7"):
            reads.append(path)
            if len(reads) == 3:
                raise OSError("head unreadable")
        return fake(path, body)

    monkeypatch.setattr(pr_auto_merge, "disarm", lambda *a, **k: pytest.fail("no head"))
    held = pr_hold.hold_existing(request, "o/n", 7)
    assert "head unreadable" in pr_hold.line(held)
    assert "hold-v1 comment missing" in pr_hold.line(held)
    job = _rec(tmp_path, result={"verdict": "done"}, state=eph.DONE, repo="o/n",
               end_publication={"pr": 7, "hold": held})
    fake.faults.clear()
    assert not hold_comment.retry(tmp_path, lambda rec: nullcontext(fake))
    saved = eph.read(tmp_path, job["name"])["end_publication"]["hold"]
    assert saved["comment"] == "verified" and "head unreadable" in pr_hold.line(saved)
    assert "hold-v1 comment" not in pr_hold.line(saved)


@pytest.mark.parametrize("fault", ["removed", "unreadable"])
def test_hold_must_survive_comment(existing, fault):
    def request(path, body=None, **kwargs):
        if existing.forge.comments and path.endswith("/pulls/7"):
            if fault == "unreadable":
                raise OSError()
            existing.info["labels"].clear()
        return existing.gh(path, body, **kwargs)

    with pytest.raises(eph.Refused, match="NOT HELD.*nothing was pushed"):
        pub.publish(existing.rec, existing.head, gh=request, git=existing.git)
    assert existing.order == ["label", "disarm"]


@pytest.mark.parametrize("replacement", [True, False])
def test_first_comment_respects_newer_hold(existing, monkeypatch, replacement):
    def disarm(*args, **kwargs):
        now = datetime.now(timezone.utc)
        if replacement:
            event = hold_event("github", now, 2)
            event["actor"]["login"] = "other"
            existing.forge.events.append(event)
        else:
            existing.forge.comments.append(dict(id=1, user={"login": "other"},
                author_association="OWNER", body='hold-v1 {"kind":"security"}', created_at=now.isoformat()))
        return "unarmed", ""

    monkeypatch.setattr(pr_auto_merge, "disarm", disarm)
    result = pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert result["hold"]["comment"] == "superseded"
    assert len(existing.forge.comments) == int(not replacement)


@pytest.mark.parametrize("fault", ["unknown", "raises", "push"])
def test_failed_publication_keeps_explanation(existing, monkeypatch, tmp_path, fault):
    from contextlib import nullcontext

    def disarm(*args, **kwargs):
        if fault == "raises":
            raise OSError("disarm interrupted")
        return ("unarmed" if fault == "push" else "unknown"), ""

    monkeypatch.setattr(pr_auto_merge, "disarm", disarm)
    monkeypatch.setattr(task_checkpoint, "final_metadata", lambda *a: (TITLE, SUMMARY))
    if fault == "push":
        existing.forge.faults.add("comment-refused")

    def git_call(*args):
        if args[2] == "push":
            assert fault == "push"
            return SimpleNamespace(returncode=1)
        return existing.git(*args)

    publish = pub.publish
    monkeypatch.setattr(pub, "publish",
                        lambda rec, head, gh, git, ending_public: publish(
                            rec, head, gh=gh, git=git_call, ending_public=ending_public))
    rec = {**existing.rec, "item": "it-1", "spawned_at": 1}
    eph.write(tmp_path, rec)
    task_checkpoint.preserve(tmp_path, rec, api=existing.gh, verdict="done")
    outcome = rec["end_publication"]
    assert outcome["state"] == "unpublished"
    assert ("push refused" if fault == "push" else "disarm") in outcome["reason"]
    assert set(outcome["hold"]["pending"]) == {"body", "since", "through"}
    assert not existing.forge.comments
    rec.update(result={"verdict": "blocked"}, state=eph.DONE)
    eph.write(tmp_path, rec)
    existing.forge.faults.clear()
    for _ in range(2):
        assert not hold_comment.retry(tmp_path, lambda rec: nullcontext(existing.gh))
    assert len(existing.forge.comments) == 1
    saved = eph.read(tmp_path, rec["name"])["end_publication"]
    assert saved["reason"] == outcome["reason"]


@pytest.mark.parametrize("fault", ["removed", "unreadable"])
def test_hold_existing_rechecks_after_disarm(existing, monkeypatch, fault):
    def disarm(*args, **kwargs):
        existing.order.append("disarm")
        if fault == "removed":
            existing.info["labels"].clear()
        return "unarmed", ""

    def request(path, body=None, **kwargs):
        if fault == "unreadable" and "disarm" in existing.order and path.endswith("/pulls/7"):
            raise OSError()
        return existing.gh(path, body, **kwargs)

    monkeypatch.setattr(pr_auto_merge, "disarm", disarm)
    held = pr_hold.hold_existing(request, "o/n", 7)
    assert existing.order == ["label", "disarm"]
    assert held["set"] is False
    assert "final read-back" in held["reason"]
    assert "NOT HELD" in pr_hold.line(held)


@pytest.mark.parametrize("fault", ["ok", "refused", "missing", "moved", "lost", "partial", "unlisted",
                                    "single", "interrupted", "ready", "prefix", "other_draft",
                                    "no_hold", "two_hold", "no_wait", "two_wait", "stop", "retry"])
def test_controller_adds_only_configured_labels_to_verified_draft(ending, source, monkeypatch, fault):
    from shantytown import config
    root, ws, _ = source
    token = f"fixture-{ws.parent.name}"
    ref = root / "credential"
    ref.write_text(token)
    (root / "shantytown.toml").write_text(
        f'[ephemeral]\nforge_review_token_ref = "file:{ref}"\n'
        '[ephemeral.forge_hold_labels]\n"owner/repo" = ["hold", "wait"]\n')
    cfg, error = config.load_or_default(root)
    assert not error
    fake, note, rec = ending(forge="forgejo")
    assert fake.log == [("create", False)]
    assert "queued" in note
    assert rec["end_publication"]["hold"]["set"] is False
    assert token not in json.dumps(rec)
    assert not any(token.encode() in f.read_bytes() for f in ws.rglob("*") if f.is_file())
    if fault == "other_draft":
        fake.pull["number"] = rec["pr"] = rec["publication_binding"]["pr"] = rec["end_publication"]["pr"] = 8
        fake.pull["base"]["ref"] = "release"
        assert rec["publication"]["pr"] == 7
    if fault == "unlisted":
        cfg.ephemeral.forge_hold_labels.clear()
    if fault == "single":
        cfg.ephemeral.forge_hold_labels["owner/repo"] = ("hold",)
    if fault == "interrupted":
        rec["end_publication"]["hold"]["controller"] = "posting"
    rec.update(result={"verdict": "done"}, spawned_by="boss", administrator="boss")
    eph.write(root, rec)
    if fault == "moved":
        fake.pull["head"]["sha"] = "d" * 40
    if fault == "ready":
        fake.pull["draft"] = False
    if fault == "prefix":
        del fake.pull["draft"]
    calls, labels, notices, credentials, attempts = [], [], [], [], []
    inventory = [{"id": 81, "name": "hold"}, {"id": 90, "name": "wait"}]
    if fault.startswith("no_"):
        inventory = [row for row in inventory if row["name"] != fault[3:]]
    if fault.startswith("two_"):
        inventory.append({"id": 99, "name": fault[4:]})

    def request(path, body=None, *, method=None):
        calls.append((path, body, method))
        if path == f"repos/owner/repo/pulls/{rec['pr']}":
            return fake.pull
        if path.startswith("repos/owner/repo/labels?"):
            return inventory
        assert path == "repos/owner/repo/issues/7/labels"
        if body is None:
            return labels
        if fault in ("refused", "stop", "retry"):
            raise PermissionError(token)
        for row in [{"id": 81, "name": "hold"}, {"id": 90, "name": "wait"}]:
            if row["id"] in body["labels"] and fault != "missing" and not (
                    fault == "partial" and row["id"] == 90):
                labels.append(row)
        if fault == "lost":
            raise OSError(token)

    from shantytown import forge_lifecycle

    def controller_api(record, github, *, environ):
        credentials.append(True)
        assert environ["SHANTY_FORGE_TOKEN"] == token
        return request

    monkeypatch.setattr(forge_lifecycle, "api", controller_api)
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg: request)

    def persist(**kw):
        attempts.append(kw["key"])
        if len(attempts) == 1:
            if fault == "stop":
                raise SystemExit
            if fault == "retry":
                raise OSError
        notices.append(kw)

    monkeypatch.setattr(cli, "FilesEvents", lambda path: SimpleNamespace(persist=persist))
    args = SimpleNamespace(root=root)
    if fault == "stop":
        with pytest.raises(SystemExit):
            cli._spawn_post_queued_holds(args, cfg)
    elif fault == "retry":
        assert cli._spawn_post_queued_holds(args, cfg)
    if fault in ("stop", "retry"):
        pending = eph.read(root, rec["name"])["end_publication"]["hold"]
        assert pending["notice_pending"] and pending["controller"] == "settled"
    for _ in range(2):
        assert not cli._spawn_post_queued_holds(args, cfg)
    saved = eph.read(root, rec["name"])
    assert token not in json.dumps(saved)
    held = saved["end_publication"]["hold"]
    assert held["draft"] is True
    assert held["set"] is (fault in ("ok", "lost", "single", "prefix"))
    assert saved["result"]["verdict"] == "done"
    assert "notice_pending" not in held
    assert len(notices) == int(not held["set"])
    if fault in ("stop", "retry"):
        assert attempts == [f"ephemeral:{rec['name']}:hold"] * 2
    if fault in ("no_wait", "two_wait"):
        assert "wait" in notices[0]["detail"]
    if notices:
        assert notices[0]["to"] == "boss" and "hold missing" in notices[0]["detail"]
    writes = [(path, body, method) for path, body, method in calls if body or method]
    if fault in ("unlisted", "interrupted", "other_draft"):
        assert not credentials
        assert not calls
    elif fault in ("moved", "ready"):
        assert not credentials
        assert not writes
    elif fault in ("no_hold", "two_hold"):
        assert not writes
    else:
        assert writes == [("repos/owner/repo/issues/7/labels", {"labels": [n]}, "POST")
                          for n in ([81] if fault in ("refused", "missing", "single", "no_wait", "two_wait", "stop", "retry") else [81, 90])]
        assert calls[-1] == ("repos/owner/repo/issues/7/labels", None, None)


@pytest.mark.parametrize("draft,final,expected", [(True, True, "done"), (False, True, "blocked"),
                                                  (True, False, "blocked")])
def test_only_missing_forgejo_label_keeps_done_with_setting_off(tmp_path, monkeypatch, draft, final, expected):
    rec = _rec(tmp_path, repo="o/n", workspace=str(tmp_path), forge="forgejo")
    events = []

    def preserve(root, current, **kwargs):
        current["end_publication"] = dict(state="published", pr=7, final=final,
                                          hold={"set": False, "draft": draft, "reason": "forbidden"})
        eph.write(root, current)

    monkeypatch.setattr(task_checkpoint, "preserve", preserve)
    ended, _ = eph.finish(tmp_path, rec["name"], "done", SUMMARY, "report", now=5,
                          persist_event=lambda **kw: events.append(kw), comment=lambda *a: None,
                          schedule_teardown=lambda name: None)
    assert ended["result"]["verdict"] == expected
    if expected == "done":
        from shantytown import job_evidence
        assert "hold missing" in job_evidence.summary(ended, "evidence")
        assert "hold missing" in ended["result"]["summary"]
        assert len(events) == 1 and "hold missing" in events[0]["detail"]


@pytest.mark.parametrize("labels", ['[]', '["other"]', '["hold", "HOLD"]', '["hold", "a", "b"]'])
def test_controller_label_configuration_requires_hold_and_at_most_one_extra(tmp_path, labels):
    from shantytown import config
    (tmp_path / "shantytown.toml").write_text(
        f'[ephemeral.forge_hold_labels]\n"owner/repo" = {labels}\n')
    cfg, error = config.load_or_default(tmp_path)
    assert "forge_hold_labels" in error
    assert not cfg.ephemeral.forge_hold_labels


def test_review_explanation_does_not_prove_exclusive_review_ownership(ending):
    # A single explanation must not hide either reason for keeping the draft.
    fake, _, rec = ending(hold=True, listed=HOLD_LIST, files=GUARD_CHANGE)
    assert parse_hold(fake.comments[0]["body"])["kind"] == "security"
    policy = rec["end_publication"]["hold_policy"]
    assert policy == rec["publication"]["hold_policy"]
    assert policy["sources"] == ["manual", "protected"]
    assert policy["review_only"] is False
    assert pr_hold.LIST in policy["because"]
    assert rec["end_publication"]["hold"] == {
        "set": True, "draft": True, "event": 1, "actor": "writer",
        "because": policy["because"],
    }


@pytest.mark.parametrize("details,expected_source", [
    (None, "manual"),
    (hold_comment.DEFAULT, "manual"),
    (dict(kind="decision", reason="awaits a decision", until="decision"), "decision"),
])
def test_explicit_hold_cannot_mask_protected_path(ending, details, expected_source):
    fake, note, rec = ending(listed=HOLD_LIST, files=GUARD_CHANGE, details=details)
    policy = rec["publication"]["hold_policy"]
    assert policy == rec["end_publication"]["hold_policy"]
    assert policy["sources"] == [expected_source, "protected"] and not policy["review_only"]
    assert pr_hold.LIST in note and fake.pull["draft"]
    comment = parse_hold(fake.comments[0]["body"])
    assert comment["kind"] == ("security" if expected_source == "manual" else "decision")
    assert rec["publication"]["hold"]["actor"] == "writer"


@pytest.mark.parametrize("path,exempt", [("module.py", False), ("docs/page.md", True)])
def test_task_review_policy_to_queue_once(ending, source, monkeypatch, path, exempt):
    import test_pr_auto_merge
    root, _, job = source
    job["repo"] = "o/n"
    fake, _, rec = ending(hold=False, listed=HOLD_LIST, files=[path])
    policy = rec["publication"]["hold_policy"]
    assert policy["review_only"] and not policy["sources"]
    assert policy["node_id"] == fake.pull["node_id"]
    assert policy["base"] == fake.pull["base"]["sha"]
    head = policy["head"]
    assert head == rec["publication"]["head"]
    assert not fake.events and not fake.comments
    monkeypatch.setattr(test_pr_auto_merge, "HEAD", head)
    forge = test_pr_auto_merge.Forge()
    forge.info.update(fake.pull)
    forge.node.update(id=policy["node_id"], headRefOid=head)
    forge.changed = [{"filename": path, "status": "modified"}]
    forge.after = "queue"
    mode = cli._spawn_review_mode(SimpleNamespace(root=root), "o/n", reader=lambda *a, **k: [],
                                  pr=7, head=head, gh=forge.gh)
    assert (mode == "none") == exempt
    if not exempt:
        with pytest.raises(pr_auto_merge.ReviewRequired):
            forge.arm(review_mode=mode)
    verdict = None if exempt else {"approved": True}
    for _ in range(2):
        assert forge.arm(review_mode=mode, verdict=verdict)[0] == "enqueued"
    assert len(forge.calls) == 1

def test_explicit_repair_still_checks_protected_paths(existing, monkeypatch):
    monkeypatch.setattr(pr_hold, "branch_reason", lambda *args: "path list unreadable")
    receipt = pub.publish(existing.rec, existing.head, gh=existing.gh, git=existing.git)
    assert receipt["hold_policy"]["sources"] == ["manual", "protected"]
    assert receipt["hold_policy"]["because"] == "path list unreadable"
    assert parse_hold(existing.forge.comments[0]["body"])["kind"] == "security"


def test_protected_publication_takes_over_prior_review_label(reviewed):
    del reviewed.rec["hold"]
    reviewed.refuse()
    reviewed.rec["publication"] = {"pr": 7, "hold": {"set": True, "because": "protected path"}}
    eph.write(reviewed.root, reviewed.rec)
    reviewed.approve()
    assert reviewed.names() == ["hold"] and not reviewed.armed()
