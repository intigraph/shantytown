import os
from subprocess import CompletedProcess

import pytest

from shantytown import cli, config, ephemeral as eph, job_apply as apply, job_launch
from shantytown.actor_identity import IdentityError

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
def spec(tmp_path, monkeypatch):
    monkeypatch.setattr(job_launch, "protected", lambda path: None)
    name = "eph-apply-123abc"
    key = tmp_path / ".config/shuttle/keys" / (name + ".pk8")
    key.parent.mkdir(parents=True)
    key.write_text("fixture")
    key.chmod(0o600)
    return dict(home=str(tmp_path), principal=name, request=job_launch.request_fields(request()),
                uid=os.getuid(), environment={"PATH": "/usr/bin"}, review=None,
                apply=dict(dispatcher=SCRIPT, lock_dir=str(tmp_path), preflight_repo="/opt/site",
                           identity="scoped", forge_url="https://forge.example",
                           guard=["/opt/check"], verify=["/opt/version", "web"]))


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
    assert "v1 -> v2" in apply.run(spec, invoke)
    manual = [SCRIPT, "--limit", "web", "--tags", "http,metrics", "--ref", SHA, "--identity", "scoped"]
    assert [a for a in calls if a[0] == SCRIPT] == [manual + ["--dry-run"], manual + ["--confirm"]]
    assert [a[0] for a in calls] == ["/opt/check", "/opt/version", "/opt/stage", "/opt/check",
                                      SCRIPT, "/opt/check", SCRIPT, "/opt/version"]
    with pytest.raises(FileExistsError):
        apply.run(spec, invoke)


def test_legacy_and_missing_key_never_dispatch(spec, tmp_path):
    spec["apply"]["identity"] = "legacy"
    with pytest.raises(IdentityError, match="scoped"):
        apply.run(spec, pytest.fail)
    spec["apply"]["identity"] = "scoped"
    next(tmp_path.rglob("*.pk8")).unlink()
    with pytest.raises(eph.Refused, match="MISSING"):
        apply.run(spec, pytest.fail)


@pytest.mark.parametrize("step,rc,message", [(1, 2, "legacy only"), (3, 1, "failure"),
    (3, 0, "DEPLOY_HELD"), (3, 0, "REFUSED"), (3, 0, "UNSIGNED"), (4, 0, "operator hold"),
    (5, 75, "unverified"), (6, 1, "wrong version")])
def test_terminal_at_first_failure(spec, step, rc, message):
    calls = []
    def invoke(argv, **kwargs):
        calls.append(argv)
        if len(calls) == step:
            return CompletedProcess(argv, rc, "", message)
        return CompletedProcess(argv, 0, "ok", "")
    with pytest.raises(eph.Refused):
        apply.run(spec, invoke)
    assert len(calls) == step
    if step < 5:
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
