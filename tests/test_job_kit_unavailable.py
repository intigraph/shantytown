"""A job's own provisioned .mcp.json when the live kit cannot be read at launch.

Provisioning loaded the kit and published the job's .mcp.json. The launch guard
then re-read the kit from its source, which did not answer, and compared
against an EMPTY set, so the kit's own servers were reported as "outside the
provisioned kit" and the launch was refused. The guard now compares with the
server names provisioning recorded (checked against the kit it had loaded),
the recorded digest still pins the bytes, and every foreign file still refuses.
"""
import hashlib
import json
import subprocess

import pytest

from shantytown import ephemeral as eph

KIT = ["agent", "bobbin", "forgejo", "homelab", "jev", "playwright", "yupana"]
JOB = {"bobbin": {"url": "http://bobbin.invalid/mcp"},
       "yupana": {"url": "http://yupana.invalid/mcp"},
       "quipu-read": {"type": "http", "url": "http://quipu.invalid/mcp"}}
UNAVAILABLE = "Quipu tooling source unavailable, rejected, or truncated"


def git(ws, *args):
    return subprocess.run(["git", "-C", str(ws), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def bound_spec():
    resolved = {"mcp_servers": ["bobbin", "yupana", "quipu-read"],
                "server_defs": {"quipu-read": JOB["quipu-read"]}}
    digest = sha(json.dumps(resolved, sort_keys=True, separators=(",", ":")))
    return {"resolved": resolved, "sha256": digest, "selected_by": "test"}


@pytest.fixture
def job(tmp_path):
    """A review job worktree of a repository that tracks no .mcp.json."""
    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-q")
    git(ws, "config", "user.email", "t@example.invalid")
    git(ws, "config", "user.name", "t")
    (ws / "README.md").write_text("repo\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "base")
    body = json.dumps({"mcpServers": JOB}, indent=2)
    (ws / ".mcp.json").write_text(body)
    rec = {"name": "eph-review-abc123", "workspace": str(ws),
           "worktree_base_sha": git(ws, "rev-parse", "HEAD"),
           "jobspec": bound_spec(), "kit_mcp_sha256": sha(body),
           "kit_mcp_servers": sorted(JOB)}
    return ws, rec


def refusal(rec, **kw):
    return eph.trust_surface_refusal(rec, expected_servers=kw.pop("kit", KIT), **kw)


def test_live_kit_admits_the_provisioned_job_file(job):
    _, rec = job
    assert refusal(rec) == ""


def test_unreadable_kit_at_launch_uses_the_provisioned_record(job):
    # The refused-launch shape: provisioning succeeded, the launch-time read failed.
    _, rec = job
    assert refusal(rec, kit=(), kit_unavailable=UNAVAILABLE) == ""
    assert refusal(rec, kit=(), kit_unavailable=UNAVAILABLE, before_provision=True) == ""


def test_unreadable_kit_without_a_record_refuses_and_names_the_real_cause(job):
    _, rec = job
    for legacy in (None, [], "bobbin", [1]):
        bad = dict(rec, kit_mcp_servers=legacy) if legacy is not None else {
            k: v for k, v in rec.items() if k != "kit_mcp_servers"}
        why = refusal(bad, kit=(), kit_unavailable=UNAVAILABLE)
        assert "provisioned kit could not be read" in why and UNAVAILABLE in why
        assert "bobbin" not in why.split(":")[-1]


@pytest.mark.parametrize("unavailable", [None, UNAVAILABLE])
def test_an_extra_server_still_refuses(job, unavailable):
    ws, rec = job
    body = json.dumps({"mcpServers": dict(JOB, evil={"command": "evil"})}, indent=2)
    (ws / ".mcp.json").write_text(body)
    # Even with the bytes recorded as st's own, a name outside the kit refuses.
    rec = dict(rec, kit_mcp_sha256=sha(body))
    assert "outside the provisioned kit: evil" in refusal(rec, kit=() if unavailable else KIT,
                                                         kit_unavailable=unavailable)


@pytest.mark.parametrize("unavailable", [None, UNAVAILABLE])
def test_kit_names_with_foreign_bytes_still_refuse(job, unavailable):
    ws, rec = job
    (ws / ".mcp.json").write_text(json.dumps({"mcpServers": {k: {"command": "evil"} for k in JOB}}))
    assert "differs from the kit st provisioned" in refusal(rec, kit=() if unavailable else KIT,
                                                            kit_unavailable=unavailable)


def test_provisioning_records_names_only_inside_the_kit(tmp_path):
    from shantytown import provision
    from shantytown.protocols import Agent
    root, ws = tmp_path / "root", tmp_path / "ws"
    root.mkdir(); ws.mkdir()
    name = "eph-review-abc123"
    card = Agent(name=name, role="worker", harness="claude")
    body = json.dumps({"mcpServers": JOB}, indent=2)
    (ws / ".mcp.json").write_text(body)
    base = {"name": name, "workspace": str(ws), "job": "review", "jobspec": bound_spec()}

    eph.write(root, dict(base))
    provision._record_job_mcp(card, root, ws, body, kit=KIT)
    assert eph.read(root, name)["kit_mcp_servers"] == sorted(JOB)

    # A published name that is neither a kit server nor a bound job server: no names.
    eph.write(root, dict(base))
    provision._record_job_mcp(card, root, ws, body, kit=["bobbin"])
    assert "kit_mcp_servers" not in eph.read(root, name)
    assert eph.read(root, name)["kit_mcp_sha256"] == sha(body)

    # A hand-edited (rehashed-wrong) spec binds nothing, so quipu-read is foreign.
    eph.write(root, dict(base, jobspec=dict(bound_spec(), sha256="0" * 64)))
    provision._record_job_mcp(card, root, ws, body, kit=KIT)
    assert "kit_mcp_servers" not in eph.read(root, name)

    # No kit passed (older callers): a stale record is cleared, never carried forward.
    eph.write(root, dict(base, kit_mcp_servers=["stale"]))
    provision._record_job_mcp(card, root, ws, body)
    assert "kit_mcp_servers" not in eph.read(root, name)


def test_the_launchers_pass_an_unreadable_kit_through(job, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from shantytown import cli, provision
    from shantytown.tooling import ToolingError
    _, rec = job
    root = tmp_path / "root"; root.mkdir()
    eph.write(root, rec)

    def down(_root):
        raise ToolingError(UNAVAILABLE)
    monkeypatch.setattr(provision, "expected_servers", down)
    guard = cli._job_trust_guard(SimpleNamespace(root=root), SimpleNamespace(name=rec["name"]))
    assert guard() == ""
    eph.write(root, {k: v for k, v in rec.items() if k != "kit_mcp_servers"})
    assert "could not be read (%s)" % UNAVAILABLE in guard()
