"""Apply jobs under the ordinary job account ([ephemeral.apply] attended).

Off by default. Each rule an apply keeps is shown refusing here, because this
path has no separate account behind it to catch a mistake."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from shantytown import cli, config, ephemeral as eph, forge_lifecycle, job_apply_attended as attended, job_launch
from test_ephemeral import _st, store  # noqa: F401

SHA = "a" * 40
REPO = Path(__file__).resolve().parents[1]
GREEN = (("ci / tests (push)", "success"),)


class Forge:
    head, checks = SHA, GREEN

    def __call__(self, path, **kwargs):
        if path.endswith("/branches/main"):
            return {"name": "main", "commit": {"id": self.head}}
        assert f"/commits/{SHA}/statuses" in path and kwargs == {"counted": True}
        rows = [dict(id=i, context=c, status=s, url="https://forge.example/statuses/" + SHA)
                for i, (c, s) in enumerate(self.checks, 1)]
        return rows, len(rows)


@pytest.fixture
def site(store, tmp_path, monkeypatch):  # noqa: F811
    root, panes, launched = store
    forge = Forge()
    monkeypatch.setenv("SHANTY_FORGE_URL", "https://forge.example")
    monkeypatch.setattr(cli, "_request_forge", lambda *a, **kw: "forgejo")
    monkeypatch.setattr(cli, "_spawn_api", lambda *a: forge)
    monkeypatch.setattr(job_launch, "local_job", lambda: None)
    scripts = tmp_path / "source/scripts"
    scripts.mkdir(parents=True)
    log = tmp_path / "calls"
    # One real executable stands for the dispatcher and the probe. A step named
    # in `fail` exits 1, one in `quiet` prints nothing. BSD wc pads its count.
    body = f"""#!/bin/sh
step=probe
case "$*" in *--dry-run*) step=rehearsal;; *--confirm*) step=apply;; esac
echo "$step agent=$ST_AGENT repo=$APPLY_REPO drift=${{APPLY_ALLOW_SHA_DRIFT:-unset}} $*" >> {log}
[ -e {tmp_path}/on-$step ] && sh {tmp_path}/on-$step
[ -e {tmp_path}/quiet-$step ] || echo "$step: result $(wc -l < {log} | tr -d ' ')"
[ ! -e {tmp_path}/fail-$step ]
"""
    dispatcher = scripts / "ansible-apply-dispatch.sh"
    probe = tmp_path / "probe"
    for path in (dispatcher, probe):
        path.write_text(body)
        path.chmod(0o755)

    class Site:
        pass
    s = Site()
    s.root, s.panes, s.launched, s.forge, s.tmp, s.log = root, panes, launched, forge, tmp_path, log

    def configure(on="true", extra="", base="max_agents = 4\nunattended = false\n"):
        (root / "shantytown.toml").write_text(
            f"[ephemeral]\n{base}require_verified_identity = true\n"
            f'[ephemeral.apply]\nattended = {on}\ndispatcher = "{dispatcher}"\n'
            f'preflight_repo = "{tmp_path}"\nverify = ["{probe}"]\n{extra}')

    def spawn(limit="web", tags="http", *more):
        return _st(root, "--ephemeral", "--job", "apply", "--item", "it-1", "--repo", "o/n",
                   "--ref", SHA, "--limit", limit, "--tags", tags, *more)

    def as_job(name, *args):
        rec = eph.read(root, name)
        monkeypatch.chdir(rec["workspace"])
        panes.verified_actor = name
        return _st(root, *args)
    s.configure, s.spawn, s.as_job = configure, spawn, as_job
    s.calls = lambda: [line.split()[0] for line in log.read_text().splitlines()] if log.exists() else []
    s.job = lambda: next(r for r in eph.records(root) if r["state"] == eph.LIVE)
    configure()
    return s


# --- the setting ---------------------------------------------------------------

def test_off_by_default_and_when_switched_off(site, capsys):
    assert config.Ephemeral().apply == {} and not attended.enabled(config.Ephemeral())
    # Naming protected groups first must not switch the setting on.
    assert attended.configuration({"refuse_groups": ["db"]})["attended"] is False
    for write in (lambda: site.configure(on="false"),
                  lambda: (site.root / "shantytown.toml").write_text(
                      "[ephemeral]\nunattended = false\nrequire_verified_identity = true\n")):
        write()
        assert site.spawn() == cli.REFUSED
        assert "distinct protected job UID; unattended mode is off" in capsys.readouterr().err
    assert not site.launched and not eph.records(site.root)


@pytest.mark.parametrize("table, message", [
    ({"attended": "yes"}, "attended"), ({"atended": True}, "unknown key"),
    ({"attended": True}, "needs dispatcher"), ({"refuse_groups": "db"}, "refuse_groups"),
    ({"refuse_tags": ["a,b"]}, "refuse_tags"), ({"refuse_groups": [""]}, "refuse_groups"),
    ({"dispatcher": "/opt/other.sh"}, "manual apply dispatcher"), ({"lock_dir": "locks"}, "lock_dir"),
    ({"verify": ["probe"]}, "verify"), ({"agent": "a b"}, "agent"), ([], "table")])
def test_bad_configuration_is_refused(table, message):
    with pytest.raises(ValueError, match=message):
        attended.configuration(table)


def test_config_error_names_the_file(site):
    site.configure(extra='refuse_group = ["db"]\n')
    with pytest.raises(config.ConfigError, match="shantytown.toml: ephemeral.apply has unknown key"):
        config.load(site.root)


# --- admission -----------------------------------------------------------------

def test_only_the_current_merged_main(site, capsys):
    site.forge.head = "b" * 40
    assert site.spawn() == cli.REFUSED
    assert "current merged main SHA" in capsys.readouterr().err and not site.launched


@pytest.mark.parametrize("checks, message", [
    ((), "no checks"), ((("ci / tests (push)", "pending"),), "not complete and green"),
    ((*GREEN, ("lint (push)", "failure")), "lint (push)=failure"),
    ((("Apply / run (workflow_dispatch)", "success"),), "no checks")])
def test_only_complete_green_checks(site, capsys, checks, message):
    site.forge.checks = checks
    assert site.spawn() == cli.REFUSED
    assert message in capsys.readouterr().err and not site.launched


def test_unreadable_checks_are_unknown(monkeypatch):
    def broken(*args):
        raise OSError("down")
    monkeypatch.setattr(forge_lifecycle, "commit_status", broken)
    with pytest.raises(eph.Refused, match="UNKNOWN"):
        attended.require_green(eph.Request(job="apply", item="i", repo="o/n", head=SHA), None)


def test_other_applies_and_named_checks_do_not_make_main_red(site, capsys):
    # Another group's rehearsal reports on this same commit while it runs.
    site.forge.checks = (*GREEN, ("Apply / run (workflow_dispatch)", "pending"), ("Drift (push)", "failure"))
    assert site.spawn("web", "http", "--dry-run") == cli.REFUSED
    assert "Drift (push)=failure" in capsys.readouterr().err
    site.configure(extra='ignore_checks = ["Drift (push)"]\n')
    assert site.spawn("web", "http", "--dry-run") == cli.OK
    assert "attended apply under the ordinary job account" in capsys.readouterr().out


@pytest.mark.parametrize("limit, tags", [("all", "http"), ("web", "all"), ("web:db", "http"), ("web", "")])
def test_one_group_and_explicit_tags(site, limit, tags):
    assert site.spawn(limit, tags) == cli.REFUSED
    assert not site.launched


@pytest.mark.parametrize("limit, tags, line", [
    ("storage-main", "http", "group storage-main is not for apply jobs"),
    ("Storage-Main", "http", "group Storage-Main is not for apply jobs"),
    ("web", "http,firewall", "tag firewall is not for apply jobs")])
def test_protected_groups_and_tags(site, capsys, limit, tags, line):
    site.configure(extra='refuse_groups = ["storage-*"]\nrefuse_tags = ["firewall"]\n')
    assert site.spawn(limit, tags) == cli.REFUSED
    assert line in capsys.readouterr().err and not site.launched
    assert site.spawn("web", "http") == cli.OK


def test_the_dispatcher_identity_is_not_a_crew_member(site, capsys):
    site.configure(extra='agent = "boss"\n')
    assert site.spawn() == cli.REFUSED
    assert "crew member" in capsys.readouterr().err and not site.launched


def test_one_apply_per_group_and_several_groups_at_once(site, capsys):
    assert site.spawn("web") == cli.OK
    assert site.spawn("WEB", "other") == cli.REFUSED
    assert "already has an apply job" in capsys.readouterr().err
    assert site.spawn("db") == cli.OK
    assert len(site.launched) == 2
    site.job()  # both stay live
    assert {r["limit"] for r in eph.live(site.root)} == {"web", "db"}


def test_one_apply_per_group_ignores_the_case_of_the_repo(site, capsys):
    assert site.spawn("web") == cli.OK
    assert site.spawn("web", "http", "--repo", "O/N") == cli.REFUSED
    assert "already has an apply job" in capsys.readouterr().err and len(site.launched) == 1


@pytest.mark.parametrize("limit, tags, line", [
    ("Storage-Main", "http", "group Storage-Main is not for apply jobs"),
    ("web", "http,firewall", "tag firewall is not for apply jobs")])
def test_the_refuse_lists_also_bind_a_protected_apply(site, capsys, limit, tags, line):
    # attended stays off: the lists protect a group from every apply job.
    protected = "unattended = true\nunattended_uid_ready = true\n"
    lists = 'refuse_groups = ["storage-*"]\nrefuse_tags = ["firewall"]\n'
    site.configure(on="false", extra=lists, base=protected)
    assert site.spawn(limit, tags) == cli.REFUSED
    assert line in capsys.readouterr().err
    # Control: another scope passes the lists and stops at the slot check.
    assert site.spawn("web", "http") == cli.REFUSED
    assert "protected job UID admission failed" in capsys.readouterr().err
    assert not site.launched and not eph.records(site.root)


# --- a queued apply ------------------------------------------------------------
#
# A full pool queues an apply. Nothing decided when it was queued may carry over
# to its start: the checks can turn red, a refuse list can grow and another apply
# can leave the group held while the ticket waits.

FULL = "max_agents = 1\nunattended = false\n"


@pytest.fixture
def queued(site, monkeypatch):
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    site.comments = []
    monkeypatch.setattr(cli, "_spawn_item_comment",
                        lambda a, **k: lambda item, text: site.comments.append((item, text)))
    return site


def _queue(site, capsys):
    """Fill the pool of one with an apply on db and queue one on web."""
    site.configure(base=FULL)
    assert site.spawn("db") == cli.OK
    assert site.spawn("web") == cli.OK
    assert "QUEUED" in capsys.readouterr().out
    (ticket,) = eph.tickets(site.root)
    assert (ticket["job"], ticket["limit"], ticket["tags"]) == ("apply", "web", "http")
    return site.job()["name"]


def _start_refused(site, capsys, line):
    assert _st(site.root, "--drain") == cli.REFUSED
    assert line in capsys.readouterr().err
    assert len(site.launched) == 1 and not eph.tickets(site.root)
    assert all(r["limit"] != "web" for r in eph.records(site.root))
    assert site.calls() == []
    ((item, text),) = site.comments
    dropped, = eph.dropped(site.root, time.time())
    assert line in dropped["reason"]
    assert item == "it-1" and "startup failed" in text and line not in text


def test_a_full_pool_queues_an_apply_that_starts_when_nothing_changed(queued, capsys):
    site = queued
    _end(site, _queue(site, capsys))
    assert _st(site.root, "--drain") == cli.OK
    assert len(site.launched) == 2 and not eph.tickets(site.root)
    assert site.job()["limit"] == "web" and site.job()["apply_attended"]


@pytest.mark.parametrize("checks, line", [
    ((("ci / tests (push)", "failure"),), "checks on --ref are not complete and green: ci / tests (push)"),
    ((("ci / tests (push)", "pending"),), "checks on --ref are not complete and green: ci / tests (push)"),
    ((), "no checks are recorded on --ref; green is unproved")])
def test_a_queued_apply_reads_the_checks_again_at_its_start(queued, capsys, checks, line):
    site = queued
    _end(site, _queue(site, capsys))
    site.forge.checks = checks
    _start_refused(site, capsys, line)


@pytest.mark.parametrize("extra, line", [
    ('refuse_groups = ["WEB"]\n', "group web is not for apply jobs"),
    ('refuse_tags = ["http"]\n', "tag http is not for apply jobs")])
def test_a_queued_apply_reads_the_refuse_lists_again_at_its_start(queued, capsys, extra, line):
    site = queued
    _end(site, _queue(site, capsys))
    site.configure(base=FULL, extra=extra)
    _start_refused(site, capsys, line)


def test_a_queued_apply_is_refused_at_its_start_by_a_hold_on_its_group(queued, capsys):
    site = queued
    # The ticket does not reserve web, so an apply with other tags may take the
    # free slot first and lose its dispatcher step; its group is then held.
    _end(site, _queue(site, capsys))
    other = _interrupt(site, scope=("web", "dns"))
    _end(site, other)
    assert eph.tickets(site.root)
    capsys.readouterr()
    assert _st(site.root, "--drain") == cli.REFUSED
    err = capsys.readouterr().err
    assert f"the outcome of {other}'s apply on web is UNKNOWN" in err and f"--clear-apply {other}" in err
    assert len(site.launched) == 2 and not eph.tickets(site.root)
    assert [r["name"] for r in eph.records(site.root) if r["limit"] == "web"] == [other]


def test_the_job_may_only_run_and_report(site):
    assert site.spawn() == cli.OK
    rec = site.job()
    assert rec["worktree_of"] is None and "never start it again" in eph.prompt(rec)
    claude = eph.attended_settings(dict(rec, harness="claude"), unattended=False)["permissions"]
    assert claude["allow"] == ["Read(./**)", "Bash(st agent spawn --run-apply)",
                               "Bash(st agent spawn --report:*)", "Bash(st agent stats --begin-task it-1)"]
    assert "Edit" in claude["deny"] and "Bash(git:*)" in claude["deny"]
    rules = eph.codex_job_rules(dict(rec, harness="codex"), unattended=False)
    allowed = [line for line in rules.splitlines() if '"allow"' in line]
    assert len(allowed) == 3 and any("--run-apply" in line for line in allowed)
    # A protected job keeps its own rules.
    assert eph.attended_settings(dict(rec, harness="claude", apply_attended=False), unattended=False) is None


# --- the run -------------------------------------------------------------------

def test_rehearses_then_applies_once_with_probes_on_the_item(site, monkeypatch, capsys):
    monkeypatch.setenv("APPLY_ALLOW_SHA_DRIFT", "1")
    site.configure(extra='agent = "apply-jobs"\n')
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    assert site.as_job(name, "--run-apply") == cli.OK
    assert site.calls() == ["probe", "rehearsal", "apply", "probe"]
    lines = site.log.read_text().splitlines()
    scope = f"--limit web --tags http --ref {SHA}"
    assert lines[1] == f"rehearsal agent=apply-jobs repo=o/n drift=unset {scope} --identity scoped --dry-run"
    assert lines[2].endswith(f"{scope} --identity scoped --confirm")
    text = attended.evidence(eph.read(site.root, name))
    assert "passed" in text and "before probe: probe: result 1" in text
    assert "rehearsal: rehearsal: result 2" in text and "verify: probe: result 4" in text
    rec = eph.read(site.root, name)
    assert text in eph.report_text(dict(rec, result=dict(verdict="done", summary="ok", cause="report")))
    # Never twice, not even after a success, and not from a stale snapshot.
    eph.write(site.root, {k: v for k, v in rec.items() if k != "apply_run"})
    capsys.readouterr()
    assert site.as_job(name, "--run-apply") == cli.REFUSED
    assert "never run twice" in capsys.readouterr().out and len(site.calls()) == 4


@pytest.mark.parametrize("marker, step, calls", [
    ("fail-probe", "before probe", ["probe"]), ("quiet-probe", "before probe", ["probe"]),
    ("fail-rehearsal", "rehearsal", ["probe", "rehearsal"]),
    ("quiet-rehearsal", "rehearsal", ["probe", "rehearsal"]),
    ("fail-apply", "apply", ["probe", "rehearsal", "apply"])])
def test_a_failed_or_unknown_step_stops_and_is_not_tried_again(site, capsys, marker, step, calls):
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    (site.tmp / marker).touch()
    assert site.as_job(name, "--run-apply") == cli.REFUSED
    assert f"blocked: {step}" in capsys.readouterr().out
    assert site.calls() == calls
    (site.tmp / marker).unlink()
    assert site.as_job(name, "--run-apply") == cli.REFUSED
    assert site.calls() == calls
    assert _st(site.root, "--report", "--verdict", "done", "--summary", "all good") == cli.REFUSED
    assert "no verified successful run" in capsys.readouterr().err
    assert _st(site.root, "--report", "--verdict", "blocked", "--summary", "held", "--dry-run") == cli.OK
    assert f"stopped: {step}" in attended.evidence(eph.read(site.root, name))


def test_a_dispatcher_hold_stops_the_run(site, capsys):
    assert site.spawn() == cli.OK
    (site.tmp / "on-rehearsal").write_text("echo 'RESULT: DEPLOY_HELD window'\n")
    assert site.as_job(site.job()["name"], "--run-apply") == cli.REFUSED
    assert "rehearsal stopped (DEPLOY_HELD)" in capsys.readouterr().out
    assert site.calls() == ["probe", "rehearsal"]


@pytest.mark.parametrize("change, message", [
    (dict(on="false"), "switched off"), (dict(extra='refuse_groups = ["web"]\n'), "group web")])
def test_a_change_of_the_setting_during_rehearsal_stops_the_apply(site, monkeypatch, capsys, change, message):
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    real = subprocess.run

    def invoke(argv, **kwargs):
        done = real(argv, **kwargs)
        if "--dry-run" in argv:
            site.configure(**change)
        return done
    monkeypatch.setattr(attended.run, "__kwdefaults__", {"invoke": invoke})
    assert site.as_job(name, "--run-apply") == cli.REFUSED
    assert message in capsys.readouterr().out and site.calls() == ["probe", "rehearsal"]


def test_a_stopped_job_never_applies(site):
    assert site.spawn() == cli.OK
    name = site.job()["name"]

    def invoke(argv, **kwargs):
        assert "--confirm" not in argv
        rec = eph.read(site.root, name)
        if "--dry-run" in argv:
            eph.write(site.root, dict(rec, state=eph.ENDING))
        return subprocess.CompletedProcess(argv, 0, "ok", "")
    with pytest.raises(eph.Refused, match="job ended before apply"):
        attended.run(site.root, name, load=lambda: config.load(site.root).ephemeral.apply,
                     forge_url="https://forge.example", invoke=invoke)


def test_no_other_job_can_run_an_apply(site, capsys):
    site.panes.verified_actor = "boss"
    assert _st(site.root, "--run-apply") == cli.REFUSED
    assert "blocked" in capsys.readouterr().out and not site.calls()


def test_retry_is_refused(site, capsys):
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    assert _st(site.root, "--retry", name) == cli.REFUSED
    assert len(site.launched) == 1 and eph.read(site.root, name)["state"] == eph.LIVE


def test_a_long_run_is_not_idle_but_a_dead_one_is_unknown(site):
    assert site.spawn() == cli.OK
    rec = site.job()
    late = rec["spawned_at"] + eph.IDLE_TIMEOUT_S + 60
    rec["apply_run"] = dict(state="running", pid=os.getpid(), step="rehearsal", observed={})
    eph.write(site.root, rec)
    assert eph._idle(site.root, rec, late) is False
    gone = subprocess.Popen(["true"])
    gone.wait()
    rec["apply_run"]["pid"] = gone.pid
    eph.write(site.root, rec, _apply_update=True)
    assert eph._idle(site.root, rec, late) is True
    assert "UNKNOWN, interrupted at rehearsal" in attended.evidence(rec)
    assert attended.report_refusal(rec, "done")


# --- an apply nobody saw finish ------------------------------------------------

def _end(site, name):
    """The job is over, as after a deadline, --stop or a usage limit."""
    with eph.lock(site.root):
        eph.write(site.root, dict(eph.read(site.root, name), state=eph.DONE, ended_at=1.0))


def _interrupt(site, step="--confirm", error=KeyboardInterrupt, scope=()):
    """Run a job and lose it during one dispatcher step."""
    assert site.spawn(*scope) == cli.OK
    name = site.job()["name"]

    def invoke(argv, **kwargs):
        if step in argv:
            raise error
        return subprocess.CompletedProcess(argv, 0, "ok", "")
    with pytest.raises((KeyboardInterrupt, eph.Refused)):
        attended.run(site.root, name, load=lambda: config.load(site.root).ephemeral.apply,
                     forge_url="https://forge.example", invoke=invoke)
    return name


@pytest.mark.parametrize("error", [KeyboardInterrupt, subprocess.TimeoutExpired("dispatch", 10800)])
def test_an_interrupted_or_unknown_apply_holds_its_group(site, capsys, error):
    name = _interrupt(site, error=error)
    _end(site, name)
    capsys.readouterr()
    for more in ((), ("--repo", "O/N"), ("--dry-run",)):
        assert site.spawn("WEB", "other", *more) == cli.REFUSED
        err = capsys.readouterr().err
        assert f"outcome of {name}'s apply on web is UNKNOWN" in err and f"--clear-apply {name}" in err
    assert len(site.launched) == 1
    assert f"--clear-apply {name}" in attended.evidence(eph.read(site.root, name))
    # Another group is not affected.
    assert site.spawn("db") == cli.OK


def test_a_killed_process_leaves_the_group_held(site, capsys):
    # SIGKILL runs no handler: only what was on disk before the step remains.
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    (site.tmp / "on-apply").write_text("kill -9 $(ps -o ppid= -p $PPID)\n")
    child = (f"import sys; from shantytown import config, job_apply_attended as j; root = {str(site.root)!r}\n"
             f"j.run(root, {name!r}, load=lambda: config.load(root).ephemeral.apply, "
             "forge_url='https://forge.example')")
    done = subprocess.run([sys.executable, "-c", child], cwd=REPO, capture_output=True, text=True)
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert site.calls() == ["probe", "rehearsal", "apply"]
    _end(site, name)
    assert "UNKNOWN, interrupted at apply" in attended.evidence(eph.read(site.root, name))
    assert site.spawn() == cli.REFUSED
    assert "is UNKNOWN" in capsys.readouterr().err


def test_the_hold_outlives_the_job_record(site, capsys):
    name = _interrupt(site)
    # Archiving and retention move or remove finished records.
    eph.record_path(site.root, name).unlink()
    assert site.spawn() == cli.REFUSED
    assert name in capsys.readouterr().err
    clear = ("--clear-apply", name, "--reason", "checked")
    assert _st(site.root, *clear) == cli.OK
    assert _st(site.root, *clear) == cli.REFUSED  # its audit is not a second hold
    assert site.spawn() == cli.OK


@pytest.mark.parametrize("marker", ["fail-apply", "quiet-apply"])
def test_a_failed_or_silent_apply_also_holds_the_group(site, capsys, marker):
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    (site.tmp / marker).touch()
    assert site.as_job(name, "--run-apply") == cli.REFUSED
    _end(site, name)
    (site.tmp / marker).unlink()
    site.panes.verified_actor = "boss"
    assert site.spawn() == cli.REFUSED
    assert f"--clear-apply {name}" in capsys.readouterr().err


def test_a_run_that_never_reached_the_apply_holds_nothing(site):
    name = _interrupt(site, step="--dry-run")
    _end(site, name)
    assert site.spawn() == cli.OK


def test_a_finished_apply_frees_the_group_even_when_the_last_probe_fails(site):
    assert site.spawn() == cli.OK
    name = site.job()["name"]
    (site.tmp / "on-apply").write_text(f"touch {site.tmp}/fail-probe\n")
    assert site.as_job(name, "--run-apply") == cli.REFUSED
    assert site.calls() == ["probe", "rehearsal", "apply", "probe"]
    assert "--clear-apply" not in attended.evidence(eph.read(site.root, name))
    _end(site, name)
    site.panes.verified_actor = "boss"
    assert site.spawn() == cli.OK


def test_no_apply_starts_when_the_hold_cannot_be_written(site, monkeypatch):
    assert site.spawn() == cli.OK
    real = eph._write_record

    def full(root, path, data):
        if path.parent.name == "apply-holds":
            raise OSError("no space")
        real(root, path, data)
    monkeypatch.setattr(eph, "_write_record", full)
    assert site.as_job(site.job()["name"], "--run-apply") == cli.REFUSED
    assert site.calls() == ["probe", "rehearsal"]


def test_a_lead_clears_the_exact_apply_with_a_reason(site, capsys):
    (site.root / "crew" / "lea.json").write_text('{"role": "lead", "reports_to": "boss"}')
    (site.root / "crew" / "wren.json").write_text('{"role": "worker", "reports_to": "lea"}')
    name = _interrupt(site)

    def clear(actor, job, *more):
        site.panes.verified_actor = actor
        return _st(site.root, "--clear-apply", job, *more)
    why = ("--reason", "forge run ended, target checked")
    assert clear("lea", name, *why) == cli.REFUSED
    assert "still live" in capsys.readouterr().err
    _end(site, name)
    for actor in ("wren", name):
        assert clear(actor, name, *why) == cli.REFUSED
    assert clear("lea", name) == cli.REFUSED
    assert "--reason" in capsys.readouterr().err
    assert clear("lea", "eph-apply-other", *why) == cli.REFUSED
    assert "holds no group" in capsys.readouterr().err
    assert clear("lea", name, *why, "--dry-run") == cli.OK
    assert site.spawn() == cli.REFUSED
    assert clear("lea", name, *why) == cli.OK
    (kept,) = (eph.ledger_dir(site.root) / "apply-holds").glob("cleared-*.json")
    audit = json.loads(kept.read_text())
    assert (audit["job"], audit["cleared_by"], audit["reason"]) == (name, "lea", why[1])
    assert clear("lea", name, *why) == cli.REFUSED
    assert site.spawn() == cli.OK


def test_a_run_whose_process_survived_the_job_cannot_be_cleared(site, monkeypatch, capsys):
    name = _interrupt(site)
    _end(site, name)
    rec = eph.read(site.root, name)
    rec["apply_run"].update(state="running", pid=os.getpid())
    eph.write(site.root, rec, _apply_update=True)
    argv = {"line": "st agent spawn --run-apply"}
    monkeypatch.setattr(attended, "_command", lambda pid: argv["line"])
    clear = ("--clear-apply", name, "--reason", "checked")
    assert _st(site.root, *clear) == cli.REFUSED
    assert "still running" in capsys.readouterr().err
    argv["line"] = None                  # unreadable is not proof that it ended
    assert _st(site.root, *clear) == cli.REFUSED
    argv["line"] = "/usr/bin/unrelated"  # the number was reused
    assert _st(site.root, *clear) == cli.OK


def test_an_unreadable_hold_refuses(site, capsys):
    name = _interrupt(site)
    _end(site, name)
    (path,) = (eph.ledger_dir(site.root) / "apply-holds").glob("*.json")
    path.write_text("{")
    assert site.spawn() == cli.REFUSED
    assert "UNKNOWN" in capsys.readouterr().err and len(site.launched) == 1


def test_a_hold_also_refuses_a_protected_apply(site, capsys):
    name = _interrupt(site)
    _end(site, name)
    site.configure(on="false", base="unattended = true\nunattended_uid_ready = true\n")
    capsys.readouterr()
    assert site.spawn("Web") == cli.REFUSED
    assert f"--clear-apply {name}" in capsys.readouterr().err
