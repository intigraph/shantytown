"""A task launch used to drop --summary, and --no-pr never meant read-only: jobs
asked for a read-only assessment published tests and notes. These tests compare
the previewed prompt with the one actually delivered, direct and queued, and
show every publication path refusing for a read-only job while still working
for an ordinary one."""
import json
import os
import subprocess
import types

import pytest

from shantytown import cli, ephemeral as eph, read_only_job as ro, recruit
from shantytown import publication_receipt, quiet_time, task_checkpoint, task_publication
from shantytown import terminal_reconciliation, workspace_preservation
from test_ephemeral import store  # noqa: F401 - fixture
from test_ephemeral import _st, _two_slots
from test_task_publication import _linked_item, git, repair  # noqa: F401 - fixture

BRIEF = "Assess the {pilot} offline.\n- read-only: no code change, PR or live action\n- END-OF-BRIEF 100%"
TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--harness", "claude", "--item")


@pytest.fixture
def live(store, monkeypatch):  # noqa: F811
    """The store with its real startup delivery; only the terminal is faked."""
    root, panes, _ = store
    typed = []
    monkeypatch.setattr(eph, "deliver", lambda text, **kw: (typed.append(text), (True, "started"))[1])
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    monkeypatch.setattr(eph, "detached_teardown", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")

    def launch(a, card, panes_, runtime, **kw):
        panes.new_session(card.pane)
        a._startup_delivered = bool(cli._deliver_startup_inbox(a, card, panes, card.pane))
        return cli.OK
    monkeypatch.setattr(cli, "_launch", launch)
    return root, panes, typed


def _brief_in(text):
    return text.split(ro._BRIEF_OPEN + "\n", 1)[1].split("\n" + ro._BRIEF_CLOSE, 1)[0]


def _job_section(text):
    return text[text.index(ro._BANNER):text.index(ro._BRIEF_CLOSE)]


def _enter(monkeypatch, panes, rec):
    monkeypatch.setenv("SHANTY_AGENT", rec["name"])
    monkeypatch.chdir(rec["workspace"])
    panes.verified_actor = rec["name"]


def _no_publication(monkeypatch):
    def publish(*a, **k):
        pytest.fail("a read-only job reached publication")
    for module, name in ((task_checkpoint.preflight, "run"), (task_checkpoint, "snapshot"),
                         (task_checkpoint, "publish"), (task_publication, "publish"),
                         (workspace_preservation, "rescue")):
        monkeypatch.setattr(module, name, publish)


# --- preview equals delivery --------------------------------------------------

@pytest.mark.parametrize("linked", [False, True])
def test_dry_run_and_startup_deliver_the_same_read_only_job(live, repair, monkeypatch, capsys, linked):  # noqa: F811
    root, _panes, typed = live
    extra = ["--no-pr"]
    if linked:
        info = repair[2]
        assert git("-C", cli._resolve_repo("o/n"), "fetch", repair[5], info["head"]["sha"]).returncode == 0
        _linked_item(monkeypatch, info, [], link="Earlier work: o/n#7")
        extra = []
    args = (*TASK, "it-1", "--read-only", "--summary", BRIEF, *extra)
    assert _st(root, *args, "--dry-run") == cli.OK
    preview = capsys.readouterr().out
    assert eph.records(root) == [] and typed == []
    assert _st(root, *args) == cli.OK
    (rec,) = eph.live(root)
    (text,) = typed
    assert _brief_in(preview) == _brief_in(text) == BRIEF
    assert _job_section(preview) == _job_section(text)
    assert rec["read_only"] is True and rec["task_brief"] == BRIEF
    assert rec.get("pr") == (7 if linked else None)
    for step in ("PUBLISH FIRST", "--publish", "acceptance criteria. Read it", "st repo pr",
                 "Repair the existing PR"):
        assert step not in text, step
    assert "--verdict <done|blocked|failed>" in text


def test_an_ordinary_task_gets_its_brief_and_keeps_its_publishing_steps(live):
    root, _panes, typed = live
    brief = "Only the parser half; leave the docs."
    assert _st(root, *TASK, "it-1", "--no-pr", "--summary", brief) == cli.OK
    (rec,) = eph.live(root)
    assert "read_only" not in rec and rec["no_pr"] is True
    assert _brief_in(typed[0]) == brief
    assert "PUBLISH FIRST" in typed[0] and ro._BANNER not in typed[0]


def test_a_task_without_a_brief_is_unchanged(live):
    root, _panes, typed = live
    assert _st(root, *TASK, "it-1", "--no-pr") == cli.OK
    (rec,) = eph.live(root)
    assert not {"task_brief", "read_only"} & set(rec)
    assert "TASK BRIEF" not in typed[0] and "PUBLISH FIRST" in typed[0]


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("mode", ["ordinary", "brief", "read-only"])
@pytest.mark.parametrize("state", ["red", "merged", "unknown-ci", "unknown-pr"])
def test_task_start_after_base_or_pr_change(live, monkeypatch, capsys, queued, mode, state):
    root, _, _ = live
    args = [*TASK, "it-1"]
    if mode != "ordinary":
        # A brief mentioning read-only requires an explicit choice at enqueue.
        args.extend(["--read-only" if mode == "read-only" else "--no-read-only", "--summary", BRIEF])
    if queued:
        assert _st(root, *TASK, "it-0") == cli.OK
        assert _st(root, *args) == cli.OK
        ticket, = eph.tickets(root)
        assert ticket.get("read_only", False) is (mode == "read-only")
        _two_slots(root)
        args = ["--drain"]

    if state == "red":
        from test_ephemeral import _forge
        _forge(monkeypatch, [("unit", "FAILURE")])
    else:
        info = dict(number=7, state="closed", merged=True, base={"repo": {"full_name": "o/n"}})
        _linked_item(monkeypatch, None if state == "unknown-pr" else info, [],
                     link="" if state == "unknown-ci" else "Earlier work: o/n#7")

    capsys.readouterr()
    result = _st(root, *args)
    err = capsys.readouterr().err
    accepted = state == "unknown-ci" or (mode == "read-only" and state != "unknown-pr")
    if not queued:
        assert result == (cli.OK if accepted else cli.REFUSED), err
    jobs = [r for r in eph.live(root) if r["item"] == "it-1"]
    if accepted:
        rec, = jobs
        assert rec.get("read_only", False) is (mode == "read-only")
        assert not rec.get("pr") and not rec.get("preflight_overrides")
        if state == "unknown-ci":
            # A read-only job has no change to show green: base CI is not read.
            assert ("base CI UNKNOWN" in err) is (mode != "read-only")
    else:
        assert not jobs
        assert {"red": "main is red", "merged": "already merged",
                "unknown-pr": "linked PR identity/state unproved"}[state] in err


@pytest.mark.parametrize("flag, read_only", [("--read-only", True), ("--no-read-only", False)])
def test_a_queued_job_launches_with_its_brief_and_mode(live, flag, read_only):
    root, _panes, typed = live
    brief = "--leading dash\n" + BRIEF
    assert _st(root, *TASK, "it-0") == cli.OK
    assert _st(root, *TASK, "it-1", "--no-pr", flag, "--summary=" + brief) == cli.OK
    (ticket,) = eph.tickets(root)
    assert ticket["task_brief"] == brief and ticket.get("read_only", False) is read_only
    _two_slots(root)
    assert _st(root, "--drain") == cli.OK
    (rec,) = [r for r in eph.live(root) if r["item"] == "it-1"]
    assert bool(rec.get("read_only")) is read_only and rec["no_pr"] is True
    assert _brief_in(typed[-1]) == brief
    assert ("PUBLISH FIRST" in typed[-1]) is not read_only


def test_a_requeued_launch_keeps_the_brief_and_mode(live, monkeypatch):
    root, panes, _typed = live
    monkeypatch.setattr(cli, "_launch", lambda a, card, *_: setattr(a, "_admission_busy", True) or cli.REFUSED)
    assert _st(root, *TASK, "it-1", "--read-only", "--summary", BRIEF) == cli.OK
    (ticket,) = eph.tickets(root)
    assert ticket["read_only"] is True and ticket["task_brief"] == BRIEF


def test_a_retry_keeps_the_brief_and_cannot_drop_read_only(live, capsys):
    root, _panes, typed = live
    _two_slots(root)
    assert _st(root, *TASK, "it-1", "--read-only", "--summary", BRIEF) == cli.OK
    (first,) = eph.live(root)
    assert _st(root, "--retry", first["name"], "--no-read-only") == cli.REFUSED
    assert _st(root, "--retry", first["name"], "--summary", "other") == cli.REFUSED
    assert len(eph.live(root)) == 1
    assert _st(root, "--retry", first["name"]) == cli.OK
    (second,) = eph.live(root)
    assert second["retry_of"] == first["name"] and second["read_only"] is True
    assert _brief_in(typed[-1]) == BRIEF


# --- refusals before launch ---------------------------------------------------

@pytest.mark.parametrize("args, why", [
    (("--summary", BRIEF), "--no-read-only"),
    (("--summary", "Audit it. Do not publish."), "Do not publish"),
    (("--read-only",), "needs --summary"),
    (("--read-only", "--summary", "  "), "must not be empty"),
    (("--read-only", "--summary", "x" * (ro.BRIEF_MAX_BYTES + 1)), "never truncated"),
    (("--summary", "bad \x1b[0m"), "control characters"),
    (("--read-only", "--summary", "look", "--harness", "agy"), "not enforceable on harness agy"),
    (("--read-only", "--summary", "look", "--harness", "opencode"), "not enforceable on harness opencode"),
    (("--read-only", "--summary", "look", "--job", "triage"), "only to --job task"),
])
def test_an_undeliverable_or_unenforceable_request_launches_nothing(live, capsys, args, why):
    root, _panes, typed = live
    assert _st(root, *TASK, "it-1", *args) == cli.REFUSED
    assert why in capsys.readouterr().err
    assert typed == [] and eph.records(root) == [] and eph.tickets(root) == []


def test_unattended_read_only_is_refused():
    with pytest.raises(eph.Refused, match="unattended"):
        ro.require_enforceable("codex", unattended=True)
    ro.require_enforceable("codex", unattended=False)


@pytest.mark.parametrize("lose", ["brief_block", "job_text"])
def test_a_prompt_that_loses_the_request_is_never_delivered(live, monkeypatch, capsys, lose):
    root, _panes, typed = live
    real = eph.prompt
    cut = ro._BRIEF_CLOSE if lose == "brief_block" else ro._BANNER
    monkeypatch.setattr(eph, "prompt", lambda rec: real(rec).replace(cut, ""))
    assert _st(root, *TASK, "it-1", "--read-only", "--summary", BRIEF) == cli.REFUSED
    assert "job prompt lost" in capsys.readouterr().err
    assert typed == [] and eph.live(root) == []


# --- enforcement while the job runs -------------------------------------------

def test_a_read_only_job_cannot_publish_or_write_items_through_st(live, monkeypatch, capsys):
    root, panes, _typed = live
    _no_publication(monkeypatch)
    assert _st(root, *TASK, "it-1", "--no-pr", "--read-only", "--summary", BRIEF) == cli.OK
    (rec,) = eph.live(root)
    _enter(monkeypatch, panes, rec)
    monkeypatch.setattr(cli, "_tracker", lambda *a, **k: pytest.fail("reached the tracker"))
    capsys.readouterr()
    assert _st(root, "--publish", "--head", "a" * 40) == cli.REFUSED
    assert "read-only job: publication is refused" in capsys.readouterr().err
    reason = root / "reason"
    reason.write_text("done")
    for argv in (["work", "item", "close", "it-1", "--reason-file", str(reason)],
                 ["work", "item", "comment", "it-1", "--file", str(reason)],
                 ["work", "item", "update", "it-1", "--status", "in_progress"]):
        assert cli.main(["--root", str(root), *argv]) == cli.REFUSED
        assert "is a read-only job" in capsys.readouterr().err


def _command(root, cmd, **kw):
    return types.SimpleNamespace(root=root, cmd=cmd, **kw)


def test_the_command_gate_follows_the_worktree_and_spares_other_jobs(tmp_path):
    name = "eph-task-abc123"
    rec = dict(name=name, job="task", item="it-1", state=eph.LIVE, read_only=True)
    eph.write(tmp_path, rec)
    inside = tmp_path / "wt" / name / "src"
    for cmd in ("pr", "push", "task", "go", "defer"):
        # An unset SHANTY_AGENT does not leave the job's own worktree.
        assert ro.command_refusal(_command(tmp_path, cmd), environ={}, cwd=inside)
        assert ro.command_refusal(_command(tmp_path, cmd), environ={"SHANTY_AGENT": name}, cwd="/")
        assert not ro.command_refusal(_command(tmp_path, cmd), environ={"SHANTY_AGENT": "lex"}, cwd="/")
    env = {"SHANTY_AGENT": name}
    assert not ro.command_refusal(_command(tmp_path, "spawn"), environ=env, cwd="/")
    assert not ro.command_refusal(_command(tmp_path, "item", item_action="show"), environ=env, cwd="/")
    # The Stop hook carries out an operator's after-turn stop under the job's name.
    assert not ro.command_refusal(_command(tmp_path, "stop", agent=name), environ=env, cwd=inside)
    assert ro.command_refusal(_command(tmp_path, "stop", agent="lex"), environ=env, cwd=inside)
    eph.write(tmp_path, dict(rec, read_only=False))
    assert not ro.command_refusal(_command(tmp_path, "pr"), environ=env, cwd="/")


# --- reading a hold -----------------------------------------------------------

HOLD_READS = ([], ["--status"], ["--launch-status"], ["--builds-status"])
HOLD_WRITES = (["--set"], ["--clear"], ["--probe"], ["--enable-detection"],
               ["--disable-detection"], ["--slowdown"], ["--metrics", "out.prom"])


@pytest.fixture(params=[["hold"], ["fleet", "hold"]], ids=["hold", "fleet-hold"])
def hold(request, tmp_path, monkeypatch):
    """`st hold gaming ...` as typed inside a live read-only job."""
    name = "eph-task-abc123"
    eph.write(tmp_path, dict(name=name, job="task", item="it-1", state=eph.LIVE, read_only=True))
    monkeypatch.setenv("SHANTY_AGENT", name)
    monkeypatch.chdir(tmp_path)
    return lambda *options: cli.main(["--root", str(tmp_path), *request.param, "gaming", *options])


@pytest.mark.parametrize("options", HOLD_READS, ids=" ".join)
def test_a_read_only_job_can_read_a_hold(hold, tmp_path, capsys, options):
    # A build wrapper asks this before every build and defers on exit 1.
    assert hold(*options) == cli.OK
    assert "refused" not in capsys.readouterr().err
    quiet_time.manual(tmp_path, "gaming")
    # The default hold pauses builds, not launches, so only --launch-status is clear.
    assert hold(*options) == (cli.OK if options == ["--launch-status"] else 1)


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("options", HOLD_WRITES, ids=" ".join)
def test_a_read_only_job_cannot_write_a_hold(hold, tmp_path, monkeypatch, capsys, options, held):
    if held:
        quiet_time.manual(tmp_path, "gaming")
    monkeypatch.setattr(cli, "_cmd_hold", lambda a: pytest.fail("reached the hold command"))
    assert hold(*options) == cli.REFUSED
    assert "is a read-only job" in capsys.readouterr().err
    assert (tmp_path / "gaming" / "manual").exists() is held


@pytest.mark.parametrize("read", HOLD_READS[1:], ids=" ".join)
@pytest.mark.parametrize("options", [["--slowdown"], ["--metrics", "out.prom"], ["--metrics", ""]],
                         ids=" ".join)
def test_a_reading_option_does_not_carry_a_writing_one(hold, monkeypatch, capsys, read, options):
    monkeypatch.setattr(cli, "_cmd_hold", lambda a: pytest.fail("reached the hold command"))
    # Exit 1 would answer the status question with "held".
    assert hold(*read, *options) == cli.CANNOT_TELL
    assert "is a read-only job" in capsys.readouterr().err


@pytest.mark.parametrize("value, refused", [(None, False), (False, False), (True, True), (0, True),
                                            ("", True)])
def test_an_unlisted_hold_option_is_refused(tmp_path, value, refused):
    name = "eph-task-abc123"
    eph.write(tmp_path, dict(name=name, job="task", item="it-1", state=eph.LIVE, read_only=True))
    a = _command(tmp_path, "hold", kind="gaming", status=True, new_option=value)
    assert bool(ro.command_refusal(a, environ={"SHANTY_AGENT": name}, cwd="/")) is refused


def test_a_refused_halt_status_does_not_read_as_halted(tmp_path, monkeypatch, capsys):
    name = "eph-task-abc123"
    eph.write(tmp_path, dict(name=name, job="task", item="it-1", state=eph.LIVE, read_only=True))
    monkeypatch.setenv("SHANTY_AGENT", name)
    halt = ["--root", str(tmp_path), "fleet", "halt"]
    assert cli.main([*halt, "--status"]) == cli.CANNOT_TELL
    assert cli.main([*halt, "--set", "--reason", "x"]) == cli.REFUSED
    assert capsys.readouterr().err.count("is a read-only job") == 2


@pytest.mark.parametrize("read_only", [True, False])
def test_every_controller_publication_entry_checks_the_record(tmp_path, read_only):
    rec = dict(name="eph-task-abc123", job="task", item="it-1", repo="o/n", state=eph.LIVE,
               workspace=str(tmp_path / "gone"), read_only=read_only, harness="agy")
    eph.write(tmp_path, rec)
    head = "a" * 40
    calls = [
        lambda: task_checkpoint.publish(rec, head, api=None),
        lambda: task_checkpoint.push_branch(rec, head, api=None),
        lambda: task_checkpoint.update_metadata(rec, {}, "bad title", None, api=None),
        lambda: task_publication.publish(rec, head, gh=None),
        lambda: publication_receipt.submit(tmp_path, rec["name"], {}, rec["workspace"]),
    ]
    for call in calls:
        with pytest.raises(Exception) as error:
            call()
        # The control still fails, on its missing workspace, not on this rule.
        assert ("read-only job" in str(error.value)) is read_only


def test_harness_permissions_drop_write_paths_only_for_read_only(tmp_path):
    base = dict(name="eph-task-abc123", job="task", item="it-1", repo="o/n", pr=7, harness="codex")
    normal = eph.codex_job_rules(base, unattended=False)
    narrowed = eph.codex_job_rules(dict(base, read_only=True), unattended=False)
    publish = '"st", "agent", "spawn", "--publish"], decision='
    assert publish + '"allow"' in normal and publish + '"forbidden"' not in normal
    assert publish + '"allow"' not in narrowed and publish + '"forbidden"' in narrowed
    assert '["git", ["push", "commit"' in narrowed and '["git", ["push", "commit"' not in normal
    claude = dict(base, harness="claude")
    assert eph.attended_settings(claude, unattended=False) is None
    deny = eph.attended_settings(dict(claude, read_only=True), unattended=False)["permissions"]["deny"]
    assert {"Edit", "Bash(git push:*)", "Bash(st repo:*)", "Bash(gh pr merge:*)"} <= set(deny)


def test_codex_read_only_sandbox_has_no_writable_git_dir(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    rec = dict(name="eph-task-abc123", job="task", item="it-1", harness="codex", worktree_of=str(repo),
               workspace=str(repo))
    def roots(row):
        args = eph.codex_job_sandbox(row, unattended=False, cache_home=tmp_path / "cache")
        (value,) = [a for a in args if "writable_roots" in a]
        return json.loads(value.split("=", 1)[1])
    assert str(repo / ".git") in roots(rec)
    assert str(repo / ".git") not in roots(dict(rec, read_only=True))


def test_provisioning_cannot_silently_drop_the_claude_denies(tmp_path):
    rec = dict(name="eph-task-abc123", job="task", item="it-1", harness="claude", workspace=str(tmp_path / "ws"),
               state=eph.LAUNCHING, read_only=True)
    eph.write(tmp_path, rec)
    with pytest.raises(eph.Refused, match="unproved"):
        eph.reapply_attended_settings(tmp_path, rec["name"])
    path = eph.write_attended_settings(rec, unattended=False)
    provisioned = json.dumps({"permissions": {"allow": ["Bash(ls:*)"], "deny": ["AskUserQuestion"]}})
    path.write_text(provisioned)
    rec["kit_settings_sha256"] = eph.kit_settings_sha256(path)
    eph.write(tmp_path, rec)
    eph.reapply_attended_settings(tmp_path, rec["name"])
    perms = json.loads(path.read_text())["permissions"]
    assert perms["allow"] == ["Bash(ls:*)"]
    assert {"AskUserQuestion", "Edit", "Bash(git push:*)"} <= set(perms["deny"])


def _launch_env(tmp_path, harness, *, gated=False, **rec):
    """The git settings a real launch gives this job's commands."""
    ws = tmp_path / f"ws-{harness}-{len(rec)}"
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    rec = dict(name="eph-task-abc123", job="task", item="it-1", harness=harness, workspace=str(ws),
               worktree_of=str(ws), state=eph.LAUNCHING, **rec)
    if harness == "codex":
        if gated:
            eph.write_codex_job_ssh(rec)
        args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path / "cache")
        assert all(eph._SANDBOX_ARG.fullmatch(a) or eph._no_push_arg(a) for a in args[1::2])
        assert not any(eph._no_push_arg(a[:-1] + ';id"') for a in args[1::2])
        pairs = (a.removeprefix("shell_environment_policy.set.").split("=", 1) for a in args[1::2]
                 if a.startswith("shell_environment_policy.set.GIT_")
                 or (gated and a.startswith("shell_environment_policy.set.PATH=")))
        return {key: json.loads(value) for key, value in pairs}
    path = ws / ".claude" / "settings.local.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"env": {"KEPT": "1"}}))
    rec["kit_settings_sha256"] = eph.kit_settings_sha256(path)
    eph.write(tmp_path, rec)
    eph.reapply_attended_settings(tmp_path, rec["name"])
    env = json.loads(path.read_text())["env"]
    assert env.pop("KEPT") == "1"
    if gated:
        env["PATH"] = f"{eph.write_claude_job_ssh(rec)}:{os.environ['PATH']}"
    return env


@pytest.fixture
def forge(tmp_path, monkeypatch):
    """A tree whose forge is a bare repository in tmp_path, reached by a fake ssh.

    The ssh runs the command it is given on this host and writes it down, so a push
    that gets through changes the repository. Returns (git, address, commands, refs)."""
    tree, bare, seen, tools = (tmp_path / n for n in ("tree", "forge.git", "ssh.log", "tools"))
    tools.mkdir()
    seen.touch()
    (tools / "ssh").write_text(f'#!/bin/sh\nfor last; do :; done\n'
                               'case " $* " in *" -G "*) echo "user git"; echo "hostname fixture.invalid"; '
                               'echo "port 22"; exit 0;; esac\n'
                               f'echo "$@" >> {tools}/calls\n'
                               f'echo "$last" >> {seen}\nexec sh -c "$last"\n')
    (tools / "ssh").chmod(0o755)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(tree)], check=True)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    # Nothing but the fake ssh and local files can carry anything.
    for key in ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_SSH_VARIANT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    def run(*args, env):
        # Through a shell, as a test suite's own child would be started.
        return subprocess.run(["sh", "-c", 'exec "$@"', "x", "git", "-C", str(tree), "-c", "user.name=t",
                               "-c", "user.email=t@example.org", *args],
                              env={**os.environ, **env}, capture_output=True, text=True)

    def refs():
        return subprocess.run(["git", "-C", str(bare), "for-each-ref", "--format=%(refname:short)"],
                              check=True, capture_output=True, text=True).stdout.split()
    assert run("commit", "-q", "--allow-empty", "-m", "x", env={}).returncode == 0
    return run, f"git@fixture.invalid:{bare}", lambda: seen.read_text().splitlines(), refs


@pytest.fixture(params=["claude", "codex"])
def gated_job(request, tmp_path, forge, monkeypatch):
    job_ssh = pytest.importorskip("shantytown.job_ssh")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(job_ssh, "real_ssh", lambda: str(tmp_path / "tools" / "ssh"))

    def launch(read_only):
        env = _launch_env(tmp_path, request.param, gated=True, read_only=read_only)
        assert env["PATH"].split(":")[0].endswith("/.work/job-env/ssh/bin")
        return env
    return launch


@pytest.mark.parametrize("read_only", [False, True], ids=["ordinary", "read-only"])
def test_git_through_the_job_gate(tmp_path, forge, gated_job, read_only):
    run, address, commands, refs = forge
    env = gated_job(read_only)
    # An explicit pushurl reaches the ssh check even with pushInsteadOf set.
    run("remote", "add", "origin", address, env={}).check_returncode()
    run("remote", "set-url", "--push", "origin", address, env={}).check_returncode()
    fetched = run("fetch", "origin", env=env)
    assert fetched.returncode == 0, fetched.stderr
    pushed = run("push", "origin", "main", env=env)
    if read_only:
        assert pushed.returncode and ro._NOWHERE in pushed.stderr
        assert refs() == []
    else:
        pushed.check_returncode()
        assert refs() == ["main"]
    expected = ["git-upload-pack"] if read_only else ["git-upload-pack", "git-receive-pack"]
    assert [c.split()[0] for c in commands()] == expected
    assert all("HostName=fixture.invalid" in line for line in (tmp_path / "tools/calls").read_text().splitlines())


@pytest.mark.parametrize("read_only", [False, True], ids=["ordinary", "read-only"])
def test_job_gate_refuses_a_login(forge, gated_job, read_only):
    env = gated_job(read_only)
    result = subprocess.run(["ssh", "user@fixture.invalid", "id"], env={**os.environ, **env},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 255 and "refused" in result.stderr
    assert forge[2]() == []


DEAD = "https://fixture.invalid/o/n"
#: Settings a checkout can hold -> the push that would use them. {} is the address.
PUSHES = {
    "url": ([("remote.origin.url", "{}")], ["origin", "main"]),
    "pushurl": ([("remote.origin.url", DEAD), ("remote.origin.pushurl", "{}")], ["origin", "main"]),
    "a remote added later": ([("remote.late.url", DEAD), ("remote.late.pushurl", "{}")], ["late", "main"]),
    "pushInsteadOf": ([("remote.origin.url", DEAD), ("url.{}.pushInsteadOf", DEAD)], ["origin", "main"]),
    "insteadOf": ([("remote.origin.url", DEAD), ("remote.origin.pushurl", "x:y"),
                   ("url.{}.insteadOf", "x:y")], ["origin", "main"]),
    "pushDefault": ([("remote.fork.url", DEAD), ("remote.fork.pushurl", "{}"),
                     ("remote.pushDefault", "fork"), ("push.default", "current")], []),
    "a full address": ([], ["{}", "main"]),
    "another receive-pack": ([], ["--receive-pack=/usr/bin/env git-receive-pack", "{}", "main"]),
}


@pytest.mark.parametrize("harness", ["claude", "codex"])
@pytest.mark.parametrize("way", PUSHES)
def test_no_push_from_a_read_only_job_reaches_the_forge(tmp_path, forge, harness, way):
    """A pushurl is not rewritten by pushInsteadOf, and most checkouts have one."""
    run, address, commands, refs = forge
    settings, args = PUSHES[way]
    env = _launch_env(tmp_path, harness, read_only=True)
    assert env.keys() == ro.NO_PUSH_ENV.keys()
    if harness == "codex":      # its ssh reads a file the fake one does not need
        assert "ssh -F " in env["GIT_SSH_COMMAND"] or env == ro.NO_PUSH_ENV
    for key, value in settings:
        assert run("config", key.format(address), value.format(address), env={}).returncode == 0
    push = ["push", "-q", *(a.format(address) for a in args)]
    done = run(*push, env=env)
    assert done.returncode and ro._NOWHERE in done.stderr, done.stderr
    assert commands() == [] and refs() == []        # ssh was never started
    # The same push from an ordinary job: this check can fail.
    assert run(*push, env={}).returncode == 0
    assert refs() == ["main"] and "receive-pack" in commands()[0]


@pytest.mark.parametrize("program", [
    "git-upload-pack '{0}' </dev/null; git-receive-pack", "git-upload-pack {0} </dev/null; git-receive-pack",
    "git-upload-pack --advertise-refs {0}; git-receive-pack", "git-upload-archive {0} </dev/null; git-receive-pack",
    "git-upload-pack $(git-receive-pack {0} </dev/null)", "git-upload-pack x || git-receive-pack",
    "git-upload-pack x\ngit-receive-pack"])
def test_a_push_cannot_pass_as_a_read_by_how_its_command_begins(forge, program):
    """--receive-pack names any command, and only its first word was looked at."""
    run, address, commands, refs = forge
    program = program.format(address.partition(":")[2])
    run("config", "remote.origin.url", DEAD, env={})
    run("config", "remote.origin.pushurl", address, env={})
    done = run("push", "-q", "--receive-pack=" + program, "origin", "main", env=ro.NO_PUSH_ENV)
    assert done.returncode and ro._NOWHERE in done.stderr, done.stderr
    assert commands() == [] and refs() == []
    run("push", "-q", "--receive-pack=" + program, "origin", "main", env={})
    assert "git-receive-pack" in "\n".join(commands())      # an ordinary job's ssh does get it


@pytest.mark.parametrize("command, starts", [
    ("git-upload-pack 'o/n.git'", True), ("git-upload-pack '/a b/n;x.git'", True),
    ("git-upload-pack '~me/$HOME'", True), ("git-upload-archive 'o/n.git'", True),
    ("git-receive-pack 'o/n.git'", False), ("git-upload-pack o/n.git", False), ("git-upload-pack ", False),
    ("git-upload-pack '", False), ("git-upload-pack 'o/n.git' x", False), ("git-upload-pack x'o/n.git'", False),
    ("git-upload-pack 'a'\\''b'", False), ("git-upload-pack 'a';'b'", False),
    ("git-upload-pack 'a' && x 'b'", False), ("git upload-pack 'o/n.git'", False),
    ("git-upload-pack-x 'o/n.git'", False), ("x; git-upload-pack 'o/n.git'", False), ("", False)])
def test_ssh_starts_for_a_read_of_one_quoted_path_only(forge, command, starts):
    _run, _address, commands, _refs = forge
    done = subprocess.run(["sh", "-c", ro.reading_ssh("ssh") + ' "$@"', "x", "-o", "SendEnv=GIT_PROTOCOL",
                           "git@fixture.invalid", command], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    assert commands() == ([command] if starts else [])
    assert (ro._NOWHERE in done.stderr) is not starts


def test_git_archive_still_reads_over_ssh(forge):
    run, address, commands, _refs = forge
    assert run("push", "-q", address, "main", env={}).returncode == 0
    done = run("archive", "--remote=" + address, "main", env=ro.NO_PUSH_ENV)
    assert done.returncode == 0, done.stderr
    assert commands()[-1].startswith("git-upload-archive '")


def test_an_https_push_is_rewritten_unless_the_checkout_names_a_push_address(forge):
    run, _address, commands, _refs = forge
    run("config", "remote.origin.url", DEAD, env={})
    for push in (["origin", "main"], [DEAD, "main"]):
        assert ro._NOWHERE in run("push", *push, env=ro.NO_PUSH_ENV).stderr
        assert "'https' not allowed" in run("push", *push, env={}).stderr   # the suite's own limit
    # The documented gap: only the missing login stops this one.
    run("config", "remote.origin.pushurl", DEAD, env={})
    assert "'https' not allowed" in run("push", "origin", "main", env=ro.NO_PUSH_ENV).stderr
    assert commands() == []


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_a_read_only_job_still_fetches_and_pushes_to_local_folders(tmp_path, forge, harness):
    run, address, commands, refs = forge
    (tmp_path / "ordinary").mkdir()
    assert not ro.NO_PUSH_ENV.keys() - {"GIT_SSH_COMMAND"} & _launch_env(tmp_path / "ordinary", harness).keys()
    env = _launch_env(tmp_path, harness, read_only=True)
    local = address.partition(":")[2]
    for number, url in enumerate((local, "file://" + local)):
        assert run("push", "-q", url, f"HEAD:refs/heads/x{number}", env=env).returncode == 0
    assert refs() == ["x0", "x1"]
    run("remote", "add", "origin", address, env={})
    assert run("fetch", "-q", "origin", env=env).returncode == 0
    assert len(commands()) == 1 and "upload-pack" in commands()[0]


def test_the_checkouts_own_ssh_command_still_carries_a_fetch(tmp_path, forge):
    run, address, _commands, _refs = forge
    run("config", "core.sshCommand", f"echo own >> {tmp_path}/own; ssh", env={})
    run("remote", "add", "origin", address, env={})
    assert run("fetch", "-q", "origin", env=ro.NO_PUSH_ENV).returncode == 0
    assert (tmp_path / "own").read_text() == "own\n"


def test_git_in_a_read_only_job_has_no_login_for_an_https_address(forge, monkeypatch):
    """An https pushurl reaches the forge, which refuses a push without a login."""
    run, *_ = forge
    run("config", "credential.helper", "!f() { echo username=u; echo password=p; }; f", env={})
    monkeypatch.setenv("SSH_ASKPASS", "/bin/echo")

    def fill(env):
        return subprocess.run(["git", "-C", run("rev-parse", "--show-toplevel", env={}).stdout.strip(),
                               "credential", "fill"], input="protocol=https\nhost=fixture.invalid\n\n",
                              env={**os.environ, **env}, capture_output=True, text=True)
    assert "password=p" in fill({}).stdout
    assert fill(ro.NO_PUSH_ENV).returncode and "password" not in fill(ro.NO_PUSH_ENV).stdout


def test_the_job_after_a_read_only_job_can_push(tmp_path, monkeypatch):
    for key, value in ro.NO_PUSH_ENV.items():
        monkeypatch.setenv(key, value)
    env = eph._drain_environment(tmp_path)
    assert not set(ro.NO_PUSH_ENV) & set(env)
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "gc.auto")       # someone else's setting stays
    assert eph._drain_environment(tmp_path)["GIT_CONFIG_KEY_0"] == "gc.auto"


# --- completion ---------------------------------------------------------------

@pytest.mark.parametrize("wrote", [False, True])
def test_a_read_only_report_publishes_nothing_and_leaves_the_item_alone(live, monkeypatch, capsys, wrote):
    root, panes, _typed = live
    _no_publication(monkeypatch)
    assert _st(root, *TASK, "it-1", "--no-pr", "--read-only", "--summary", BRIEF) == cli.OK
    (rec,) = eph.live(root)
    ws = rec["workspace"]
    if wrote:   # as if the harness rules had been bypassed
        assert git("-C", ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                   "--allow-empty", "-m", "test: stray").returncode == 0
    head = git("-C", ws, "rev-parse", "HEAD").stdout.strip()
    _enter(monkeypatch, panes, rec)
    assert _st(root, "--report", "--verdict", "merged", "--summary", "x") == cli.REFUSED
    assert _st(root, "--report", "--verdict", "done", "--summary", "Findings: none") in (
        cli.OK, cli.CANNOT_TELL)
    done = eph.read(root, rec["name"])
    assert done["result"]["verdict"] == "done"
    assert "end publication: none (read-only job)" in done["result"]["summary"]
    assert done["end_publication"]["state"] == "read-only"
    assert ("local commits" in done["result"]["summary"]) is wrote
    assert git("-C", ws, "rev-parse", "HEAD").stdout.strip() == head   # no snapshot commit
    assert not {"publication", "branch_checkpoint"} & set(done) and done.get("pr") is None


def test_codex_read_only_report_uses_the_delivered_file(live, monkeypatch):
    import hashlib
    from pathlib import Path
    from shantytown.protocols import SubmissionObserved
    root, panes, typed = live
    _no_publication(monkeypatch)

    def send(session, text):
        typed.append(text)
        return SubmissionObserved(session, hashlib.sha256(text.encode()).hexdigest())

    monkeypatch.setattr(panes, "capture", lambda *a, **kw: "› ")
    monkeypatch.setattr(panes, "send", send)
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--harness", "codex",
               "--item", "it-1", "--no-pr", "--read-only", "--summary", BRIEF) == cli.OK
    rec, = eph.live(root)
    _enter(monkeypatch, panes, rec)
    command, = [line.strip() for line in typed[0].splitlines()
                if line.strip().startswith("st agent spawn --report ")]
    assert "--summary " not in command
    path = Path(command.split("--summary-file ")[1])
    path.write_text("Findings with `quotes`\nand a second line")
    args = command.replace("<done|blocked|failed>", "done").split()[3:]
    assert _st(root, *args) in (cli.OK, cli.CANNOT_TELL)
    assert eph.read(root, rec["name"])["result"]["summary"].startswith(path.read_text())


def test_an_ordinary_report_still_reaches_publication(live, monkeypatch):
    root, panes, _typed = live
    seen = []
    monkeypatch.setattr(task_checkpoint, "preserve",
                        lambda root, rec, **kw: seen.append((rec["name"], kw["verdict"])) or "")
    assert _st(root, *TASK, "it-1", "--no-pr", "--summary", "Fix it.") == cli.OK
    (rec,) = eph.live(root)
    _enter(monkeypatch, panes, rec)
    assert _st(root, "--report", "--verdict", "done", "--summary", "ok") in (cli.OK, cli.CANNOT_TELL)
    assert seen == [(rec["name"], "done")]


@pytest.mark.parametrize("read_only", [True, False])
def test_only_an_ordinary_result_counts_for_the_item(tmp_path, read_only):
    rec = dict(name="eph-task-abc123", job="task", item="it-1", repo="o/n", state=eph.DONE,
               spawned_at=1, ended_at=5, result=dict(verdict="done", cause="report", summary="x"))
    if read_only:
        rec["read_only"] = True
    eph.write(tmp_path, rec)
    counted = not read_only
    assert (eph.landed_result(tmp_path, "it-1", 10) is not None) is counted
    assert (eph.latest_task_report(tmp_path, "it-1") is not None) is counted
    assert (recruit.done_reported([rec]) == {"it-1"}) is counted
    row = dict(labels=[], open_blockers=[], unreadable_deps=0, status="open")
    assert (terminal_reconciliation.acceptance(row, rec, None) == "read-only-no-closure") is read_only
    eph.write(tmp_path, dict(rec, result=dict(rec["result"], verdict="blocked")))
    assert (eph.recent_blocked_end(tmp_path, "it-1", 10) is not None) is counted


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize("with_record", [True, False])
def test_cleanup_never_rescue_pushes_a_read_only_tree(tmp_path, repair, monkeypatch, read_only, with_record):  # noqa: F811
    rec, *_ = repair
    rec = dict(rec, state=eph.DONE, read_only=read_only)
    root = tmp_path / "state"
    eph.write(root, rec)
    pushed = []
    monkeypatch.setattr(workspace_preservation, "rescue", lambda tree, owner, run, **_: pushed.append(owner) or "refused")
    why = workspace_preservation.guard(root, rec["name"], rec["workspace"], release=True,
                                       run=lambda *args: git(*args), rec=rec if with_record else None)
    assert "unpushed" in why        # kept locally in both cases
    assert pushed == ([] if read_only else [rec["name"]])
