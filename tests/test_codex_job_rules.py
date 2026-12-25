"""Attended Codex jobs get the exact per-job allowlist as exec-policy rules,
and a job stuck on an approval prompt ends as blocked (aegis-e579 ruling B)."""
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from shantytown import ephemeral as eph

LINUX_ONLY = pytest.mark.linux_only('the bubblewrap Codex sandbox')

REC = dict(job="review", repo="intigraph/example", pr=75, harness="codex", name="eph-review-x")
APPROVAL = ("• Working\n\n  Would you like to run the following command?\n\n"
            "  $ gh pr view 76 --repo intigraph/example\n\n"
            "\x1b[1m›\x1b[0m 1. Yes, proceed (y)\n"
            "  2. Yes, and don't ask again for commands that start with `gh pr view` (p)\n"
            "  3. No, and tell Codex what to do differently (esc)\n\n"
            "  Press enter to confirm or esc to cancel\n")
READY = "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n  GPT-6.1 Terra default · /w\n  ? for shortcuts\n"
NUMBERED_OUTPUT = "1. read the diff\n2. checked CI\n" + READY


def test_review_rules_allow_exactly_the_jobs_commands():
    body = eph.codex_job_rules(REC, unattended=False)
    assert '["gh", "pr", ["view", "checks", "diff"], "75", "--repo", "intigraph/example"]' in body
    assert '["st", "agent", "spawn", "--report"], decision="allow"' in body
    assert "--merge" not in body
    for forbidden in ('["git"]', '["gh", "pr", "comment"]', '["gh", "pr", "merge"]', '["gh", "api"]'):
        assert f'pattern={forbidden}, decision="forbidden"' in body


def test_merge_rules_allow_the_guarded_merge_and_no_diff():
    body = eph.codex_job_rules(dict(REC, job="merge"), unattended=False)
    assert '["gh", "pr", ["view", "checks"], "75"' in body
    assert '["st", "agent", "spawn", "--merge"], decision="allow"' in body


@pytest.mark.parametrize("rec,unattended", [
    (dict(REC, harness="claude"), False),
    (REC, True),
    (dict(REC, uid_binding={"uid": 10001}), False),
])
def test_no_rules_outside_the_attended_codex_lane(rec, unattended):
    assert eph.codex_job_rules(rec, unattended=unattended) is None


@pytest.mark.parametrize("rec", [dict(REC, job="unknown"), dict(REC, repo="bad repo"),
                                 dict(REC, pr="75; rm")])
def test_an_attended_codex_job_without_an_allowlist_gets_only_the_root_forbids(rec):
    # It is still a job on this host: root is forbidden, nothing is allowed.
    body = eph.codex_job_rules(rec, unattended=False)
    assert '["sudo"], decision="forbidden"' in body and 'decision="allow"' not in body
    assert eph.codex_job_rules(dict(rec, allow_root={"reason": "r", "by": "boss"}),
                               unattended=False) is None


def test_codex_review_is_attended_so_st_posts_the_comment():
    assert eph.attended_review(REC)
    assert "Do NOT comment on the PR" in eph._JOBS["review_attended"]


def test_rules_written_owner_only_and_never_widened(tmp_path):
    path = eph.write_codex_job_rules(REC, tmp_path, unattended=False)
    assert path == tmp_path / "rules" / eph.CODEX_RULES_FILE
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert eph.write_codex_job_rules(REC, tmp_path, unattended=False) == path
    path.write_text('prefix_rule(pattern=["gh"], decision="allow")\n')
    with pytest.raises(eph.NameTaken, match="not widening"):
        eph.write_codex_job_rules(REC, tmp_path, unattended=False)


def test_rules_never_written_through_a_symlink(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / "rules").symlink_to(real)
    with pytest.raises(eph.Refused, match="symlink"):
        eph.write_codex_job_rules(REC, home, unattended=False)
    assert not any(real.iterdir())


def _codex():
    found = shutil.which("codex")
    if not found:
        return None
    probe = subprocess.run([found, "execpolicy", "--help"], capture_output=True, text=True)
    return found if probe.returncode == 0 else None


@pytest.mark.skipif(_codex() is None, reason="needs a codex CLI with execpolicy")
@pytest.mark.parametrize("cmd,decision", [
    ("gh pr view 75 --repo intigraph/example --json headRefOid", "allow"),
    ("gh pr diff 75 --repo intigraph/example", "allow"),
    ("st agent spawn --report --verdict approve --head abc --summary-file -", "allow"),
    ("gh pr view 76 --repo intigraph/example", None),
    ("gh pr comment 75 --repo intigraph/example --body x", "forbidden"),
    ("git push origin HEAD", "forbidden"),
])
def test_codex_evaluates_the_rules_as_intended(tmp_path, cmd, decision):
    path = eph.write_codex_job_rules(REC, tmp_path, unattended=False)
    out = subprocess.run([_codex(), "execpolicy", "check", "-r", str(path), *cmd.split()],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out).get("decision") == decision


def test_approval_prompt_detection_needs_picker_and_footer():
    assert eph.awaiting_approval(APPROVAL)
    assert not eph.awaiting_approval(READY)
    assert not eph.awaiting_approval(NUMBERED_OUTPUT)
    assert not eph.awaiting_approval("")


def _live(tmp_path, **extra):
    rec = dict(name="eph-review-a1b2c3", state=eph.LIVE, deadline=10_000, spawned_at=0,
               administrator="lead", job="review", item="i", harness="codex", **extra)
    eph.write(tmp_path, rec)
    return rec


def test_unanswered_prompt_ends_blocked_after_the_wait(tmp_path):
    _live(tmp_path)
    ended = []
    end = lambda name, verdict, cause: ended.append((name, verdict, cause))
    kw = dict(pane_alive=lambda _: True, end=end, prompting=lambda _: True, prompt_wait_s=300)
    assert eph.reap(tmp_path, now=1000, **kw) == []
    assert eph.read(tmp_path, "eph-review-a1b2c3")["prompt_since"] == 1000
    assert eph.reap(tmp_path, now=1200, **kw) == [] and not ended
    eph.reap(tmp_path, now=1300, **kw)
    assert ended == [("eph-review-a1b2c3", "blocked", "approval prompt unanswered")]


def test_answered_prompt_resets_the_clock_and_unknown_never_counts(tmp_path):
    _live(tmp_path, prompt_since=1000)
    ended = []
    end = lambda *a: ended.append(a)
    eph.reap(tmp_path, now=1100, pane_alive=lambda _: True, end=end, prompting=lambda _: False)
    assert "prompt_since" not in eph.read(tmp_path, "eph-review-a1b2c3")
    eph.reap(tmp_path, now=1500, pane_alive=lambda _: True, end=end, prompting=lambda _: None)
    assert "prompt_since" not in eph.read(tmp_path, "eph-review-a1b2c3") and not ended


def test_missing_prompt_reader_ignores_stale_prompt_but_enforces_idle_timeout(tmp_path):
    rec = _live(tmp_path, prompt_since=0)
    ended = []
    kw = dict(pane_alive=lambda _: True, end=lambda *a: ended.append(a), prompt_wait_s=300)
    eph.reap(tmp_path, now=1799, **kw)
    assert ended == []
    eph.reap(tmp_path, now=1800, **kw)
    assert ended == [(rec["name"], "failed", "idle timeout")]


@pytest.mark.parametrize("job", ["triage", "task"])
def test_non_pr_jobs_get_only_the_guarded_report_command(tmp_path, job):
    rec = dict(job=job, harness="codex", name=f"eph-{job}-a1b2c3")
    path = eph.write_codex_job_rules(rec, tmp_path, unattended=False)
    body = path.read_text()
    assert body.count('decision="allow"') == 1
    assert '["st", "agent", "spawn", "--report"], decision="allow"' in body
    assert 'read its own PR' not in body
    assert '--merge' not in body
    if _codex():
        for cmd, decision in [
            (["st", "agent", "spawn", "--report", "--verdict", "blocked", "--summary-file", "-"], "allow"),
            (["st", "agent", "spawn", "--merge"], None),
            (["gh", "pr", "view", "75", "--repo", "intigraph/example"], None),
            *([(["git", "push"], "forbidden")] if job == "triage" else []),
        ]:
            result = subprocess.run([_codex(), "execpolicy", "check", "-r", str(path), *cmd],
                                    capture_output=True, text=True, check=True)
            assert json.loads(result.stdout).get("decision") == decision


TASK = dict(job="task", harness="codex", name="eph-task-a1b2c3")


@pytest.mark.skipif(_codex() is None, reason="needs a codex CLI with execpolicy")
@pytest.mark.parametrize("cmd,decision", [
    # aegis-za4f D1: a task job commits and pushes ITS OWN branch.
    ("git status", None),
    ("git diff origin/main", None),
    ("git fetch origin refs/pull/7/head", None),
    ("git show FETCH_HEAD", None),
    ("git commit -m fix", None),
    ("git push -u origin eph-task-a1b2c3", None),
    # ...but never the base branch, never a rewrite, never a direct merge.
    ("git push origin main", "forbidden"),
    ("git push origin HEAD:main", "forbidden"),
    ("git push --force origin eph-task-a1b2c3", "forbidden"),
    ("git push -f", "forbidden"),
    ("git reset --hard origin/main", "forbidden"),
    ("git rebase main", "forbidden"),
    ("gh pr merge 1 --squash", "forbidden"),
    ("gh api repos/x/y", "forbidden"),
])
def test_task_jobs_get_git_on_their_own_branch_only(tmp_path, cmd, decision):
    path = eph.write_codex_job_rules(TASK, tmp_path, unattended=False)
    out = subprocess.run([_codex(), "execpolicy", "check", "-r", str(path), *cmd.split()],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out).get("decision") == decision


@pytest.mark.skipif(_codex() is None, reason="needs a codex CLI with execpolicy")
@pytest.mark.parametrize('cmd,decision', [
    ('st agent spawn --read ci-log --read-id 12', 'allow'),
    ('gh api --method GET repos/owner/repo/actions/jobs/12/logs', 'forbidden'),
    ('gh api --method GET repos/other/repo/actions/jobs/12/logs', 'forbidden'),
    ('gh api --method POST repos/owner/repo/issues', 'forbidden'),
])
def test_controller_reads_preserve_api_refusals(tmp_path, cmd, decision):
    rec = dict(TASK, repo='owner/repo', pr=7)
    path = eph.write_codex_job_rules(rec, tmp_path, unattended=False)
    out = subprocess.run([_codex(), 'execpolicy', 'check', '-r', str(path), *cmd.split()],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out).get('decision') == decision


def test_task_sandbox_is_network_plus_exact_roots_never_full_access(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "no-ssh-home"))
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    rec = dict(TASK, worktree_of=str(repo))
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path / "cache")
    assert args[0::2] == ["-c", "-c", "-c"]
    joined = " ".join(args)
    assert 'sandbox_mode="workspace-write"' in joined
    assert "sandbox_workspace_write.network_access=true" in joined
    assert "danger-full-access" not in joined and "approval_policy" not in joined
    roots = json.loads(args[-1].split("=", 1)[1])
    assert roots == [str(tmp_path / "cache" / "shantytown" / "read-budget-v1"),
                     str((repo / ".git").resolve())]


@pytest.mark.parametrize("rec,unattended", [
    (dict(TASK, job="review", repo="a/b", pr=1), False),
    (dict(TASK, job="triage"), False),
    (dict(TASK, harness="claude"), False),
    (TASK, True),
    (dict(TASK, uid_binding={"uid": 10001}), False),
])
def test_only_attended_codex_task_jobs_get_a_sandbox_profile(tmp_path, rec, unattended):
    assert eph.codex_job_sandbox(rec, unattended=unattended, cache_home=tmp_path) is None
    assert eph.write_codex_job_sandbox(rec, tmp_path / "home", unattended=unattended,
                                       cache_home=tmp_path) is None


def test_sandbox_file_round_trips_and_is_never_widened(tmp_path):
    home = tmp_path / "home"
    path = eph.write_codex_job_sandbox(TASK, home, unattended=False, cache_home=tmp_path / "c")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert (tmp_path / "c" / "shantytown" / "read-budget-v1").is_dir()
    args = eph.codex_daemon_sandbox_args(TASK["name"], home)
    assert args == (eph.codex_job_build_args()
                    + ["-c", "features.shell_snapshot=false",
                       "-c", "features.shell_snapshot_v2=false"]
                    + eph.codex_job_sandbox(
                        TASK, unattended=False, cache_home=tmp_path / "c"))
    # Another card never reads it, and a crew name never reads anything.
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args("eph-task-ffffff", home)  # the file names another job
    assert eph.codex_daemon_sandbox_args("ellie", home) == []
    # Same content is idempotent; different content refuses.
    assert eph.write_codex_job_sandbox(TASK, home, unattended=False, cache_home=tmp_path / "c") == path
    with pytest.raises(eph.Refused):
        eph.write_codex_job_sandbox(TASK, home, unattended=False, cache_home=tmp_path / "other")


@pytest.mark.parametrize("bad", ['sandbox_mode="danger-full-access"', 'approval_policy="never"',
                                 "sandbox_workspace_write.network_access=true --dangerously-bypass"])
def test_a_tampered_sandbox_file_refuses_rather_than_widens(tmp_path, bad):
    home = tmp_path / "home"
    eph.write_codex_job_sandbox(TASK, home, unattended=False, cache_home=tmp_path)
    path = home / eph.CODEX_SANDBOX_FILE
    data = json.loads(path.read_text())
    data["args"][1] = bad
    path.write_text(json.dumps(data))
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args(TASK["name"], home)


def test_a_linked_worktree_job_also_gets_its_own_gitdir_as_a_root(tmp_path, monkeypatch):
    """aegis-za4f. MEASURED 2026-11-25 (eph-task-450024): from inside a linked
    worktree Codex keeps <common>/worktrees/<name> read-only even under a
    writable common dir, so `git add` could not create index.lock. The gitdir
    must be named explicitly."""
    # Operator scratch roots are independent of the linked-worktree gitdir contract.
    monkeypatch.setattr(eph, "codex_task_scratch_roots", lambda: [])
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    rec = dict(TASK, worktree_of=str(repo), workspace=str(wt))
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path / "cache")
    roots = json.loads(next(a for a in args if a.startswith("sandbox_workspace_write.writable_roots="))
                       .split("=", 1)[1])
    common = str((repo / ".git").resolve())
    assert roots[1] == common
    assert roots[2].startswith(common + "/worktrees/") and len(roots) == 4


OWN = dict(TASK, item="aegis-x1")
OWN_READ = ('prefix_rule(pattern=["st", "work", "item", "show", "aegis-x1"], '
            'decision="allow", justification="st job: read its own item")')


def test_task_job_rules_allow_the_exact_read_of_its_own_item():
    # aegis-kxu: before, the only allow was --report, so the prompt's first
    # command (`st work item show <own item>`) stopped on an approval prompt.
    body = eph.codex_job_rules(OWN, unattended=False)
    assert OWN_READ in body
    # The first task declaration now precedes the item read (aegis-ssx5.6.12).
    assert ('prefix_rule(pattern=["st", "agent", "stats", "--begin-task", "aegis-x1"], '
            'decision="allow", justification="st job: declare its own session task")') in body
    assert '["st", "agent", "spawn", "--report"], decision="allow"' in body
    assert body.count('decision="allow"') == 3
    assert '"*"' not in body and "aegis-x1*" not in body


@pytest.mark.parametrize("rec", [
    dict(OWN, job="triage"), dict(OWN, job="review", repo="a/b", pr=1),
    dict(OWN, job="merge", repo="a/b", pr=1),
    dict(OWN, item="aegis-*"), dict(OWN, item="aegis-x1 aegis-y2"), dict(OWN, item="$(id)"),
    dict(OWN, item=""), TASK,
])
def test_no_item_read_rule_outside_a_task_job_with_a_literal_item(rec):
    body = eph.codex_job_rules(rec, unattended=False)
    assert "read its own item" not in body and '"show"' not in body


def test_claude_task_job_is_unaffected():
    assert eph.codex_job_rules(dict(OWN, harness="claude"), unattended=False) is None
    assert eph.attended_settings(dict(OWN, harness="claude"), unattended=False) == \
        eph.attended_settings(dict(TASK, harness="claude"), unattended=False)


@pytest.mark.skipif(_codex() is None, reason="needs a codex CLI with execpolicy")
@pytest.mark.parametrize("cmd,decision", [
    ("st work item show aegis-x1", "allow"),
    ("st work item show aegis-x1 --result-json", "allow"),
    ("st work item show aegis-x2", None),
    ("st work item show aegis-x10", None),
    ("st work item show aegis-*", None),
    ("st work item show *", None),
    ("st work item update aegis-x1 --status in_progress", None),
    ("st work item close aegis-x1", None),
    ("st work item comment aegis-x1", None),
    ("st work item aegis-x1 show", None),
])
def test_codex_admits_only_the_own_item_read(tmp_path, cmd, decision):
    path = eph.write_codex_job_rules(OWN, tmp_path, unattended=False)
    out = subprocess.run([_codex(), "execpolicy", "check", "-r", str(path), *cmd.split()],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out).get("decision") == decision


# aegis-cxy: inside Codex's bubblewrap sandbox root-owned files read as uid 65534,
# so ssh refused /etc/ssh/ssh_config.d/* and every codex task job's push failed.


def _ssh_home(tmp_path, monkeypatch, name="home"):
    home = tmp_path / name
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("Host github.com\n  User git\n")
    monkeypatch.setenv("HOME", str(home))
    return home


def test_task_sandbox_points_git_ssh_at_the_user_config(tmp_path, monkeypatch):
    home = _ssh_home(tmp_path, monkeypatch)
    args = eph.codex_job_sandbox(TASK, unattended=False, cache_home=tmp_path / "c")
    want = f'shell_environment_policy.set.GIT_SSH_COMMAND="ssh -F {home}/.ssh/config"'
    assert args[-2:] == ["-c", want]
    # The daemon admits exactly what the spawner wrote.
    dh = tmp_path / "daemon"
    eph.write_codex_job_sandbox(TASK, dh, unattended=False, cache_home=tmp_path / "c")
    assert eph.codex_daemon_sandbox_args(TASK["name"], dh)[-1] == want


@pytest.mark.parametrize("make", ["absent", "dir"])
def test_no_readable_user_config_leaves_ssh_alone(tmp_path, monkeypatch, make):
    home = tmp_path / "h"
    if make == "dir":
        (home / ".ssh" / "config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    assert eph.codex_job_ssh_command() is None
    args = eph.codex_job_sandbox(TASK, unattended=False, cache_home=tmp_path / "c")
    assert not any("GIT_SSH_COMMAND" in a for a in args)


def test_a_path_the_shell_would_reinterpret_is_refused(tmp_path, monkeypatch):
    _ssh_home(tmp_path, monkeypatch, name="h;touch pwned")
    assert eph.codex_job_ssh_command() is None


@pytest.mark.parametrize("value", [
    'shell_environment_policy.set.GIT_SSH_COMMAND="ssh -F /x; rm -rf /"',
    'shell_environment_policy.set.GIT_SSH_COMMAND="sh -c id"',
    'shell_environment_policy.set.GIT_SSH_COMMAND="ssh -F /x -o ProxyCommand=id"',
    'shell_environment_policy.set.PATH="/tmp"',
])
def test_a_tampered_ssh_override_refuses_the_launch(tmp_path, value):
    home = tmp_path / "daemon"
    home.mkdir()
    (home / eph.CODEX_SANDBOX_FILE).write_text(json.dumps(
        {"schema": "st-job-sandbox/v1", "name": TASK["name"], "args": ["-c", value]}))
    with pytest.raises(eph.Refused):
        eph.codex_daemon_sandbox_args(TASK["name"], home)


def _bwrap_ok():
    try:
        return subprocess.run([_codex(), "sandbox", "-c", 'sandbox_mode="workspace-write"', "--",
                               "true"], capture_output=True, timeout=30).returncode == 0
    except Exception:
        return False


@LINUX_ONLY
@pytest.mark.skipif(not Path("/etc/ssh/ssh_config").is_file() or os.geteuid() == 0,
                    reason="needs a root-owned system ssh config and a non-root runner")
def test_real_sandbox_ssh_reads_config_only_with_the_override(tmp_path, monkeypatch):
    """Positive and negative control in the real Codex sandbox: `ssh -G` (config
    parse only, no network) fails on a host whose /etc/ssh Include is root-owned
    and passes once GIT_SSH_COMMAND's -F is applied."""
    if shutil.which("ssh") is None or not _bwrap_ok():
        pytest.skip("no ssh or no working Codex sandbox here")
    home = _ssh_home(tmp_path, monkeypatch)
    ssh = eph.codex_job_ssh_command()
    base = [_codex(), "sandbox", "-c", 'sandbox_mode="workspace-write"', "--"]
    plain = subprocess.run(base + ["ssh", "-G", "github.com"], capture_output=True, text=True,
                           timeout=60)
    fixed = subprocess.run(base + ["sh", "-c", ssh + " -G github.com"], capture_output=True,
                           text=True, timeout=60, env={**os.environ, "HOME": str(home)})
    assert fixed.returncode == 0, fixed.stderr
    if not any(Path("/etc/ssh/ssh_config.d").glob("*.conf")):
        pytest.skip("no system Include here; the unfixed control cannot fail")
    assert plain.returncode != 0 and "Bad owner" in plain.stderr


def _scratch_file(home, text):
    path = home / ".config" / "shantytown" / "codex-task-writable-roots"
    path.parent.mkdir(parents=True)
    path.write_text(text)


def test_task_sandbox_adds_host_declared_scratch_roots(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cargo_tmp, fixtures = tmp_path / "cargo-tmp", tmp_path / "fixtures" / "1000"
    cargo_tmp.mkdir()
    fixtures.mkdir(parents=True)
    _scratch_file(home, f"# forced build scratch\n{cargo_tmp}\n\n{fixtures}  # guard namespace\n{cargo_tmp}\n")
    args = eph.codex_job_sandbox(TASK, unattended=False, cache_home=tmp_path / "cache")
    roots = json.loads(args[-1].split("=", 1)[1])
    assert roots == [str(tmp_path / "cache" / "shantytown" / "read-budget-v1"), str(cargo_tmp), str(fixtures)]
    assert "danger-full-access" not in " ".join(args)


def test_no_scratch_file_keeps_the_exact_roots(tmp_path):
    assert eph.codex_task_scratch_roots(tmp_path / "home") == []


@pytest.mark.parametrize("entry", ["relative/dir", "/", "{missing}", "{link}", "{inhome}", "{home}"])
def test_scratch_roots_refuse_anything_but_a_real_directory_outside_home(tmp_path, entry):
    home = tmp_path / "home"
    (home / "inside").mkdir(parents=True)
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    entry = entry.format(missing=tmp_path / "missing", link=tmp_path / "link",
                         inhome=home / "inside", home=home)
    _scratch_file(home, entry + "\n")
    with pytest.raises(eph.Refused):
        eph.codex_task_scratch_roots(home)


def test_unattended_or_non_task_jobs_never_read_scratch_roots(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    _scratch_file(home, "relative/would-refuse\n")
    assert eph.codex_job_sandbox(TASK, unattended=True, cache_home=tmp_path) is None
    assert eph.codex_job_sandbox(dict(TASK, job="review", repo="a/b", pr=1),
                                 unattended=False, cache_home=tmp_path) is None


def test_sandbox_has_no_capacity_lock(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'operator'))
    eph.write_codex_job_sandbox(TASK, tmp_path / 'daemon', unattended=False,
                                cache_home=tmp_path / 'cache')
    args = eph.codex_job_sandbox(TASK, unattended=False, cache_home=tmp_path / 'cache')
    assert 'plate-capacity' not in str(args)
    assert not (Path.home() / '.local/state/shantytown/plate-capacity').exists()


def test_real_sandbox_claim_progress_and_comment(tmp_path, monkeypatch):
    if not _bwrap_ok():
        pytest.skip('no working Codex sandbox here')
    import sys
    monkeypatch.setenv('HOME', str(tmp_path / 'operator'))
    ws = tmp_path / 'workspace'
    ws.mkdir()
    rec = dict(TASK)
    eph.write_codex_job_sandbox(rec, tmp_path / 'daemon', unattended=False,
                                cache_home=tmp_path / 'cache')
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path / 'cache')
    # Exclude temporary parents so the negative control cannot inherit write
    # access through /tmp rather than the profile's exact lock-file grant.
    args += ['-c', 'sandbox_workspace_write.exclude_slash_tmp=true',
             '-c', 'sandbox_workspace_write.exclude_tmpdir_env_var=true']
    script = '''
from argparse import Namespace
from pathlib import Path
import sys
sys.path.insert(0, SOURCE)
from shantytown.files import FilesTracker
from shantytown import work_item, plate_capacity
tracker = FilesTracker(Path.cwd() / 'items')
item = tracker.create('sandbox claim')
plate_capacity.guard_producers(tracker, lambda *args: None)
result = work_item.command(Namespace(item=item.id, item_action='update', dry_run=False,
    assignee=OWNER, status='in_progress'), tracker)
assert result['result'] == 'verified'
assert tracker.get(item.id).assignee == OWNER
assert tracker.get(item.id).status == 'in_progress'
body = Path('comment.txt')
body.write_text('sandbox progress verified')
result = work_item.command(Namespace(item=item.id, item_action='comment', dry_run=False,
    file=body), tracker)
assert result['comment'] == 'verified'
'''.replace('OWNER', repr(rec['name'])).replace('SOURCE', repr(str(Path(eph.__file__).resolve().parent.parent)))
    base = [_codex(), 'sandbox', *args, '--', sys.executable, '-c', script]
    fixed = subprocess.run(base, cwd=ws, capture_output=True, text=True, timeout=60)
    assert fixed.returncode == 0, fixed.stderr


def test_profile_claim_and_progress_with_readonly_controller_state(tmp_path, monkeypatch):
    import errno
    from argparse import Namespace
    from shantytown import work_item, plate_capacity
    from shantytown.files import FilesTracker
    monkeypatch.setenv('HOME', str(tmp_path / 'operator'))
    eph.write_codex_job_sandbox(TASK, tmp_path / 'daemon', unattended=False,
                                cache_home=tmp_path / 'cache')
    args = eph.codex_job_sandbox(TASK, unattended=False, cache_home=tmp_path / 'cache')
    roots = json.loads(next(a.split('=', 1)[1] for a in args
                            if a.startswith('sandbox_workspace_write.writable_roots=')))
    lock_root = Path.home() / '.local/state/shantytown/plate-capacity'
    assert 'plate-capacity' not in str(roots)
    original = Path.open
    def sandbox_open(path, *args, **kwargs):
        if path == lock_root or lock_root in path.parents:
            raise OSError(errno.EROFS, 'Read-only file system', str(path))
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', sandbox_open)
    tracker = FilesTracker(tmp_path / 'items')
    item = tracker.create('sandbox claim')
    plate_capacity.guard_producers(tracker, lambda *args: None)
    claim = Namespace(item=item.id, item_action='update', dry_run=False,
                      assignee=TASK['name'], status='in_progress')
    assert work_item.command(claim, tracker)['result'] == 'verified'
    assert tracker.get(item.id).assignee == TASK['name']
    assert tracker.get(item.id).status == 'in_progress'
    body = tmp_path / 'comment.txt'
    body.write_text('sandbox progress verified')
    assert work_item.command(Namespace(item=item.id, item_action='comment',
        dry_run=False, file=body), tracker)['comment'] == 'verified'


def test_teardown_removes_only_owned_rules(tmp_path, monkeypatch):
    from shantytown import codex_daemon
    monkeypatch.setattr(codex_daemon, "runtime_home", lambda name: tmp_path)
    path = eph.write_codex_job_rules(REC, tmp_path, unattended=False)
    rec = dict(REC, codex_rules=str(path))
    monkeypatch.setattr(eph, "_try_remove_workspace", lambda *a, **kw: "absent")
    out = eph._teardown_io(tmp_path, rec["name"], rec, git=None)
    assert out["codex_rules_teardown"] == "removed"
    assert not path.exists()
    eph.write_codex_job_rules(dict(REC, pr=76), tmp_path, unattended=False)
    assert eph.remove_codex_job_rules(rec).startswith("retained")
    assert path.exists()
    path.rename(tmp_path / "other")
    path.symlink_to(tmp_path / "other")
    assert eph.remove_codex_job_rules(rec).startswith("retained")
    assert path.is_symlink()


def test_new_pr_does_not_strand_the_original_task_rules(tmp_path, monkeypatch):
    from shantytown import codex_daemon
    monkeypatch.setattr(codex_daemon, "runtime_home", lambda name: tmp_path)
    rec = dict(REC, job="task", pr=None)
    path = eph.write_codex_job_rules(rec, tmp_path, unattended=False)
    rec.update(codex_rules=str(path), codex_rules_sha256=eph.kit_settings_sha256(path), pr=75)
    assert eph.remove_codex_job_rules(rec) == "removed"
    assert not path.exists()
