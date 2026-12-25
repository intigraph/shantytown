"""A dry-run apply names its plan and the gate; on a Mac the real run never reaches sudo."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, job_apply, job_apply_plan, job_launch
from shantytown.actor_identity import IdentityError
from test_ephemeral import _st, store  # noqa: F401

SHA = "a" * 40
APPLY = ("--ephemeral", "--job", "apply", "--item", "it-1", "--repo", "o/goldblum",
         "--ref", SHA, "--limit", "macbookair-stiwi", "--tags", "mac_scheduled_pilot")
POLICY = dict(dispatcher="/opt/manual/scripts/ansible-apply-dispatch.sh", lock_dir="/var/locks",
              preflight_repo="/opt/goldblum", identity="scoped", forge_url="https://forge.example",
              guard=["/opt/check-holds"], verify=["/opt/probe", "chaski-pin"])


@pytest.fixture
def mac(store, monkeypatch):  # noqa: F811
    root, _, launched = store
    monkeypatch.setattr(job_apply_plan, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setenv("SHANTY_PHYSICAL_HOST", "macbookair-stiwi")
    merged = []
    monkeypatch.setattr(job_apply, "require_merged", lambda req, api: merged.append(req.head))
    sudo = []
    real_run = job_launch.subprocess.run

    def run(argv, *args, **kwargs):
        if argv and "sudo" in str(argv[0]):
            sudo.append(argv)
            raise AssertionError("sudo spawned on the Mac host path")
        return real_run(argv, *args, **kwargs)
    monkeypatch.setattr(job_launch.subprocess, "run", run)
    return SimpleNamespace(root=root, launched=launched, merged=merged, sudo=sudo)


def _no_slot(*a, **kw):
    raise IdentityError("host needs an explicit bounded protected slot plan")


def test_mac_dry_run_names_ref_host_probe_verify_and_stops(mac, monkeypatch, capsys):
    selected = []

    def select(req, **kw):
        selected.append(kw["native_probe"])
        return {"apply": POLICY}, "d" * 64
    monkeypatch.setattr(job_launch, "select", select)
    assert _st(mac.root, *APPLY, "--dry-run") == cli.OK
    out = capsys.readouterr().out
    assert mac.merged == [SHA] and selected == [False]
    assert f"o/goldblum at {SHA} (current merged main, proved)" in out
    assert "host: macbookair-stiwi (darwin); target group macbookair-stiwi" in out
    assert "before numbers: /opt/probe chaski-pin, recorded before any change" in out
    assert "verify step: /opt/probe chaski-pin" in out
    assert "rehearsal /opt/manual/scripts/ansible-apply-dispatch.sh --limit macbookair-stiwi" in out
    steps = out.split("steps: ")[1].splitlines()[0]
    assert steps.index("guard") < steps.index("before") < steps.index("rehearsal") < steps.index("apply")
    assert "Mac rule: no sudo" in out and "no Mac setting is changed" in out
    assert "real run: REFUSED (apply requires a distinct protected job UID" in out
    assert job_apply_plan.MAC_REFUSAL in out and "stopped: dry run; nothing was run" in out
    assert not mac.sudo and not mac.launched and not eph.records(mac.root)


def test_mac_dry_run_without_a_slot_says_unknown_not_a_guess(mac, monkeypatch, capsys):
    monkeypatch.setattr(job_launch, "select", _no_slot)
    assert _st(mac.root, *APPLY, "--dry-run") == cli.OK
    out = capsys.readouterr().out
    assert "before numbers: UNKNOWN (no protected apply slot readable" in out
    assert "verify step: UNKNOWN" in out and "real run: REFUSED" in out
    assert not mac.sudo and not eph.records(mac.root)


def test_mac_real_run_stays_refused_by_the_existing_gate(mac, monkeypatch, capsys):
    monkeypatch.setattr(job_launch, "select", lambda *a, **kw: pytest.fail("slot read on a real run"))
    assert _st(mac.root, *APPLY) == cli.REFUSED
    assert "distinct protected job UID" in capsys.readouterr().err
    assert not mac.sudo and not mac.launched and not eph.records(mac.root)


def test_mac_unattended_real_run_is_refused_before_sudo(mac, monkeypatch, capsys):
    (mac.root / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 1\nunattended = true\nunattended_uid_ready = true\n"
        "require_verified_identity = true\nrecruit = false\n")
    def select(req, *, native_probe, **kw):
        # As the real selector does once a slot matches: a native UID check via sudo.
        if native_probe:
            job_launch.subprocess.run(["/usr/bin/sudo", "-n", "--", "check"])
        return {"apply": POLICY}, "d" * 64
    monkeypatch.setattr(job_launch, "select", select)
    assert _st(mac.root, *APPLY) == cli.REFUSED
    assert job_apply_plan.MAC_REFUSAL in capsys.readouterr().err
    assert not mac.sudo and not mac.launched and not eph.records(mac.root)


def test_linux_plan_has_no_mac_refusal_and_names_the_guard():
    req = eph.Request(job="apply", item="it-1", repo="o/n", forge="forgejo", head=SHA,
                      limit="web", tags="http")
    out = "\n".join(job_apply_plan.lines(req, host="alpha", policy=POLICY, platform="linux"))
    assert "Mac rule" not in out and "REFUSED" not in out
    assert "real run: gated by the apply guard" in out
    assert f"guard /opt/check-holds --limit web --tags http --ref {SHA} --identity scoped" in out
