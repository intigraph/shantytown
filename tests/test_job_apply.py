from contextlib import contextmanager
import json
import os
import sys
import secrets
import shutil
import subprocess
from subprocess import CompletedProcess

import pytest

from shantytown import cli, config, ephemeral as eph, job_apply as apply, job_apply_mailbox as mailbox, job_launch
from shantytown.actor_identity import IdentityError

DIGEST = "d" * 64
SHA = "a" * 40
SCRIPT = "/opt/manual/scripts/ansible-apply-dispatch.sh"


def request(**changes):
    return eph.Request(**(dict(job="apply", item="item-1", repo="org/site", forge="forgejo",
                               head=SHA, limit="web", tags="http,metrics") | changes))


def test_apply_parser_admission_and_prompt(tmp_path):
    args = cli.build_parser().parse_args(["agent", "spawn", "--ephemeral", "--job", "apply",
        "--item", "item-1", "--repo", "org/site", "--ref", SHA, "--limit", "web", "--tags", "http,metrics"])
    assert (args.apply_ref, args.limit, args.tags) == (SHA, "web", "http,metrics")
    rec = eph.plan(request(), root=tmp_path, policy=config.Ephemeral(max_agents=10),
                   actor="boss", administrator="boss", host=None, now=100,
                   role_of=lambda _: "administrator", name="eph-apply-123abc")
    prompt = eph.prompt(rec)
    assert "st agent spawn --run-apply" in prompt and "limit=web tags=http,metrics" in prompt
    assert "--publish" not in prompt and "SKIPPED" not in prompt
    assert job_launch.request_fields(request()) != job_launch.request_fields(request(limit="db"))


@pytest.mark.parametrize("change", [dict(head=None), dict(head="main"), dict(head="0"*40),
    dict(tags="all"), dict(tags="web,--allow-unscoped"), dict(limit="all"), dict(limit="a:b"),
    dict(repo=None), dict(pr=1), dict(checkout="/tmp")])
def test_bad_scope(change):
    with pytest.raises(eph.Refused):
        eph.validate(request(**change))


def test_merged_ref_requires_positive_evidence():
    def api(path):
        assert path == "repos/org/site/branches/main"
        return {"name": "main", "commit": {"id": SHA}}
    apply.require_merged(request(), api)
    with pytest.raises(eph.Refused):
        apply.require_merged(request(head="b"*40), api)
    with pytest.raises(eph.Refused, match="UNKNOWN"):
        apply.require_merged(request(), lambda path: {})


@pytest.fixture
def manifest(tmp_path):
    name = "eph-apply-123abc"
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "controller"
    binding = {"uid": 51001, "sha256": DIGEST}
    eph.write(root, dict(name=name, job="apply", state=eph.LIVE, uid_binding=binding))

    manifest = dict(home=str(home), principal=name, request=job_launch.request_fields(request()),
                controller_root=str(root), controller_uid=os.getuid(),
                uid=51001, environment={"PATH": "/usr/bin"}, review=None,
                apply=dict(dispatcher=SCRIPT, lock_dir=str(tmp_path), preflight_repo="/opt/site",
                           identity="scoped", forge_url="https://forge.example",
                           guard=["/opt/check"], verify=["/opt/version", "web"]))
    return manifest


@pytest.fixture
def spec(manifest, monkeypatch):
    monkeypatch.setattr(job_launch, "protected", lambda path: None)
    monkeypatch.setattr(mailbox, "submit", mailbox.receive)
    return manifest


def test_manual_argv_and_recap(spec, monkeypatch):
    monkeypatch.setenv("APPLY_REPO", "other/site")
    calls = []
    versions = iter(["v1", "v2"])
    def invoke(argv, **kwargs):
        calls.append(argv)
        assert kwargs["env"]["APPLY_REPO"] == "org/site"
        assert kwargs["env"]["ST_AGENT"] == spec["principal"]
        return CompletedProcess(argv, 0, next(versions) if argv[0] == "/opt/version" else "", "")
    spec["apply"]["stage"] = ["/opt/stage"]
    assert "v1 -> v2" in apply.run(spec, DIGEST, invoke)
    manual = [SCRIPT, "--limit", "web", "--tags", "http,metrics", "--ref", SHA, "--identity", "scoped"]
    assert [a for a in calls if a[0] == SCRIPT] == [manual + ["--dry-run"], manual + ["--confirm"]]
    assert [a[0] for a in calls] == ["/opt/check", "/opt/version", "/opt/check", "/opt/stage", "/opt/check",
                                      SCRIPT, "/opt/check", SCRIPT, "/opt/version"]


def test_legacy_never_dispatch(spec):
    spec["apply"]["identity"] = "legacy"
    with pytest.raises(IdentityError, match="scoped"):
        apply.run(spec, DIGEST, pytest.fail)


@pytest.mark.parametrize("stage", [False, True])
def test_hold_during_baseline(spec, stage):
    if stage:
        spec["apply"]["stage"] = ["/opt/stage"]
    calls = []
    def invoke(argv, **kwargs):
        calls.append(argv[0])
        held = "/opt/version" in calls and argv[0] == "/opt/check"
        return CompletedProcess(argv, 0, "DEPLOY_HELD" if held else "ok", "")
    with pytest.raises(eph.Refused, match="DEPLOY_HELD"):
        apply.run(spec, DIGEST, invoke)
    assert calls == ["/opt/check", "/opt/version", "/opt/check"]


@pytest.mark.parametrize("outcome", ["success", "failed", "uncertain"])
def test_consumption_survives_confirmation_and_home_cleanup(spec, tmp_path, outcome):
    root, name = spec["controller_root"], spec["principal"]
    stale = eph.read(root, name)
    confirmations = []
    def invoke(argv, **kwargs):
        assert eph.read(root, name)["apply_consumed"] == DIGEST
        if "--confirm" in argv:
            confirmations.append(argv)
            if outcome == "uncertain":
                raise subprocess.TimeoutExpired(argv, 10)
            if outcome == "failed":
                return CompletedProcess(argv, 1, "", "")
        return CompletedProcess(argv, 0, "ok", "")
    if outcome == "success":
        apply.run(spec, DIGEST, invoke)
    else:
        with pytest.raises(eph.Refused, match="apply (stopped|outcome UNKNOWN)"):
            apply.run(spec, DIGEST, invoke)
    shutil.rmtree(spec["home"])
    (tmp_path / "home").mkdir()
    eph.write(root, stale)
    with pytest.raises(IdentityError, match="already consumed"):
        apply.run(spec, DIGEST, pytest.fail)
    assert len(confirmations) == 1


def test_wrong_binding_never_dispatches(spec):
    root, name = spec["controller_root"], spec["principal"]
    rec = eph.read(root, name)
    rec["uid_binding"]["sha256"] = "e" * 64
    eph.write(root, rec)
    with pytest.raises(IdentityError, match="unavailable"):
        apply.run(spec, DIGEST, pytest.fail)


@pytest.mark.parametrize("step,rc,message", [(1, 2, "legacy only"), (4, 1, "failure"),
    (4, 0, "DEPLOY_HELD"), (4, 0, "REFUSED"), (4, 0, "UNSIGNED"), (5, 0, "operator hold"),
    (6, 75, "unverified"), (7, 1, "wrong version")])
def test_terminal_at_first_failure(spec, step, rc, message):
    calls = []
    def invoke(argv, **kwargs):
        calls.append(argv)
        if len(calls) == step:
            return CompletedProcess(argv, rc, "", message)
        return CompletedProcess(argv, 0, "ok", "")
    with pytest.raises(eph.Refused):
        apply.run(spec, DIGEST, invoke)
    assert len(calls) == step
    if step < 6:
        assert not any("--confirm" in a for a in calls)


def test_no_attended_fallback(monkeypatch):
    monkeypatch.setattr(job_launch, "local_job", lambda: None)
    assert not apply.execute()


def test_protected_manifest_requires_scope_and_matching_kind(spec):
    from shantytown import job_runs
    assert job_runs.definition_for("apply") == job_runs.TASK
    name = spec["principal"]
    home = "/var/lib/shantytown/agents/crew-" + name
    spec.update(version=1, uid=51001, gid=51001, controller_uid=51000, username="_stjobs",
                controller_root="/var/lib/controller", home=home, harness="codex",
                root="/var/lib/shantytown/job-stores/" + name, workspace=home + "/worktree",
                settings=home + "/settings", argv=["/usr/bin/codex"])
    assert job_launch.validate_manifest(spec, name) == spec
    del spec["request"]["tags"]
    with pytest.raises(IdentityError):
        job_launch.validate_manifest(spec, name)


@pytest.mark.parametrize("field", ["guard", "stage", "verify"])
def test_privileged_command_refused(spec, field):
    spec["apply"][field] = ["/usr/bin/sudo", "/usr/bin/true"]
    with pytest.raises(IdentityError, match="job UID"):
        apply.run(spec, DIGEST, pytest.fail)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credentials and prctl")
def test_unprivileged_apply_mailbox_and_replay(manifest, tmp_path):
    # No root-owned deployment fixture is needed. Exercise the transport and
    # dispatch loop with real executables after the manifest validation boundary.
    digest = secrets.token_hex(32)
    root, name = manifest["controller_root"], manifest["principal"]
    manifest["uid"] = os.getuid()
    rec = eph.read(root, name)
    rec["uid_binding"] = dict(uid=os.getuid(), sha256=digest)
    eph.write(root, rec)
    probe = tmp_path / "probe"
    probe.write_text("""#!/usr/bin/env python3
import os, sys
from pathlib import Path
assert 'NoNewPrivs:\\t1' in Path('/proc/self/status').read_text()
with open('calls', 'a') as out:
    print(os.geteuid(), sys.argv[-1], file=out)
print('healthy')
""")
    probe.chmod(0o700)
    manifest["apply"].update(dispatcher=str(probe), guard=[str(probe), "guard"],
                             stage=[str(probe), "stage"], verify=[str(probe), "verify"])
    child = """
import ctypes, json, sys
from shantytown import job_apply, job_launch
from shantytown.actor_identity import IdentityError
assert ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) == 0
spec, digest = json.loads(sys.stdin.read())
try:
    print(job_apply._dispatch(spec, digest))
except IdentityError as error:
    sys.exit(str(error))
job_launch.mailbox_call(spec, digest, 'submit', dict(kind='report', verdict='done', summary='ok'))
"""
    with apply_listener(manifest, digest):
        with pytest.raises(IdentityError, match="wrong apply mailbox peer"):
            mailbox.submit(dict(manifest, controller_uid=os.getuid() + 1), digest,
                           {"kind": "consume-apply"})

        def run():
            return subprocess.run([sys.executable, "-c", child], text=True, timeout=20,
                                  input=json.dumps([manifest, digest]), capture_output=True)
        first = run()
        assert first.returncode == 0, first.stderr
        assert "healthy -> healthy" in first.stdout
        assert mailbox.poll(manifest, digest)["result"]["summary"] == "ok"
        again = run()
        assert again.returncode and "already consumed" in again.stderr
        assert (tmp_path / "home/calls").read_text().splitlines() == [
            f"{os.getuid()} {leg}" for leg in ("scoped", "verify", "scoped", "stage",
                                               "scoped", "--dry-run", "scoped", "--confirm", "verify")]


@contextmanager
def apply_listener(manifest, digest):
    server = """
import json, os, sys
from shantytown import job_apply_mailbox
spec, digest = json.loads(sys.argv[1])
job_apply_mailbox.serve(spec, digest, os.getppid(), 1)
"""
    listener = subprocess.Popen([sys.executable, "-c", server, json.dumps([manifest, digest])],
                                stdout=subprocess.PIPE)
    try:
        assert listener.stdout.read(1) == b"1"
        yield
    finally:
        listener.terminate()
        listener.wait(timeout=5)
        listener.stdout.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credentials")
def test_foreign_job_cannot_consume(manifest):
    digest = secrets.token_hex(32)
    manifest["uid"] = os.getuid() + 1
    root, name = manifest["controller_root"], manifest["principal"]
    rec = eph.read(root, name)
    rec["uid_binding"] = dict(uid=manifest["uid"], sha256=digest)
    eph.write(root, rec)
    with apply_listener(manifest, digest):
        with pytest.raises((IdentityError, ConnectionResetError, BrokenPipeError)):
            mailbox.submit(manifest, digest, {"kind": "consume-apply"})
        assert "apply_consumed" not in eph.read(root, name)


def test_turn_and_report_survive_stale_snapshot(spec):
    stale = eph.read(spec["controller_root"], spec["principal"])
    turn = dict(kind="turn", token="f" * 64, context_k=10)
    for _ in range(2):
        mailbox.receive(spec, DIGEST, turn)
    mailbox.receive(spec, DIGEST, dict(kind="report", verdict="blocked", summary="held"))
    eph.write(spec["controller_root"], stale)
    state = mailbox.poll(spec, DIGEST)
    assert state["turns"] == {turn["token"]: 10}
    assert state["result"]["summary"] == "held"
    with pytest.raises(IdentityError, match="already submitted"):
        mailbox.receive(spec, DIGEST, dict(kind="report", verdict="done", summary="ok"))
