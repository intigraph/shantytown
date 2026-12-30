"""Withdraw skill alpha while unrelated skill beta changes under its approved path.

Crew removal by name needs nothing else and always runs. Every other case needs
two candidates merged together: offline snapshots (skill_snapshot.py) and job
link revocation (provision._revoke_job_skills). Without both those cases are
SKIPPED, which says nothing about pins or jobs.

test_provision_alone observes the candidates as written. No product code calls
verified_snapshot, so by itself provisioning cannot see a withdrawn pin or an
edited file. test_composed_order joins the two in this file only, to show which
join would be safe; its results are not observations of product behaviour.
"""
import hashlib
import shutil
from pathlib import Path

import pytest

import test_tooling_manifest as base
from shantytown import ephemeral, job_tools, provision as P, tooling as T

try:
    from shantytown.skill_snapshot import SkillPin, verified_snapshot
except ImportError:
    verified_snapshot = None

kit = base.kit
CANDIDATES = pytest.mark.skipif(
    verified_snapshot is None or not hasattr(P, "_revoke_job_skills"),
    reason="needs the skill snapshot and job revocation candidates merged together")

ORIGINAL = {name: f"---\nname: {name}\ndescription: Synthetic {name}\n---\n# Approved\n".encode()
            for name in ("alpha", "beta")}
EDITED = ORIGINAL["beta"].replace(b"Approved", b"Unreviewed")


class World:
    """One provisioned workspace, its approvals, and bytes approved beforehand."""

    def __init__(self, kind, kit, monkeypatch, copies=False, *, harness="codex"):
        self.kind, self.monkeypatch = kind, monkeypatch
        self.root, self.ws, _, self.data, _ = kit
        self.upstream = self.root / "reviewed"
        for name, body in ORIGINAL.items():
            (self.upstream / "v1" / name).mkdir(parents=True)
            self.document(name).write_bytes(body)
        self.approved, self.prior = (), {}
        if verified_snapshot is not None:
            self.approved = tuple(
                SkillPin(name, "v1", (("SKILL.md", hashlib.sha256(body).hexdigest()),))
                for name, body in ORIGINAL.items())
            self.prior = {name: self.verify(name) for name in ORIGINAL}
        served = self.upstream
        if copies:
            served = self.root / "copies"
            for name, snapshot in self.prior.items():
                (served / "v1" / name).mkdir(parents=True)
                for path, body in snapshot.files:
                    (served / "v1" / name / path).write_bytes(body)
        self.data["skills"] = {name: str(served / "v1" / name) for name in ORIGINAL}
        homes = [self.ws / ".claude/skills", self.ws / ".agents/skills"]
        if kind == "job":
            self.card, home = base.prepare_codex_task(kit, monkeypatch, list(ORIGINAL))
            homes.append(home / "skills")
        else:
            self.card = base.card(self.ws, harness)
        self.homes = homes
        P.provision(self.card, self.root)
        assert self.served("alpha") == [ORIGINAL["alpha"]] * len(homes)
        assert self.served("beta") == [ORIGINAL["beta"]] * len(homes)

    def document(self, name):
        return self.upstream / "v1" / name / "SKILL.md"

    def verify(self, name):
        return verified_snapshot(self.upstream, name, "v1", self.approved)

    def withdraw(self, by):
        self.approved = tuple(pin for pin in self.approved if pin.name != "alpha")
        if by == "name":
            del self.data["skills"]["alpha"]

    def damage(self, how):
        if how == "edited":
            self.document("beta").write_bytes(EDITED)
        else:
            self.document("beta").unlink()

    def served(self, name):
        """What each harness location yields: bytes, "unreadable" or "gone"."""
        out = []
        for home in self.homes:
            link = home / name
            if not link.is_symlink():
                assert not link.exists()
                out.append("gone")
            else:
                try:
                    out.append((link / "SKILL.md").read_bytes())
                except FileNotFoundError:
                    out.append("unreadable")
        return out

    def trace(self):
        """Record the steps whose order decides exposure, collapsing repeats."""
        events = []

        def spy(owner, attribute, label):
            real = getattr(owner, attribute)

            def wrapped(*args, **kwargs):
                event = label(*args)
                if event and events[-1:] != [event]:
                    events.append(event)
                return real(*args, **kwargs)
            self.monkeypatch.setattr(owner, attribute, wrapped)

        def check_source(path):
            if path == self.document("beta"):
                # The trace collapses adjacent unlinks, so check both homes here.
                if self.kind == "crew" and "alpha" not in self.data["skills"]:
                    assert self.served("alpha") == ["gone", "gone"]
                return "check beta source"

        spy(Path, "is_file", check_source)
        spy(Path, "unlink", lambda p, *a: f"unlink {p.name}" if p.name in ORIGINAL else None)
        spy(Path, "write_text", lambda p, *a: "write receipt" if p.name == T.RECEIPT else None)
        spy(job_tools, "filter_manifest", lambda manifest, profile: "apply job profile"
            if profile is not None else None)
        if hasattr(P, "_record_job_skills"):
            spy(P, "_record_job_skills", lambda *a: "write job record")
        return events


def attempt(action):
    try:
        action()
    except (P.ProvisionError, ValueError) as exc:
        return str(exc)
    return None


MISSING = "canonical skill source unavailable: beta"
PROFILE = "JobSpec skills are not provisioned: alpha"
FINISH = ["check beta source", "write receipt"]
# The second profile read is provisioning's closing self-check.
JOB_FINISH = ["apply job profile", *FINISH, "write job record", "apply job profile"]


@pytest.mark.parametrize("kind,by,how,error,alpha,events", [
    # Crew retires alpha even when checking beta will abort provisioning.
    ("crew", "name", "edited", None, "gone", ["unlink alpha", *FINISH]),
    ("crew", "name", "missing", MISSING, "gone", ["unlink alpha", "check beta source"]),
    # Jobs revoke before the profile refusal; beta is never examined.
    pytest.param("job", "name", "edited", PROFILE, "gone",
                 ["unlink alpha", "apply job profile"], marks=CANDIDATES),
    pytest.param("job", "name", "missing", PROFILE, "gone",
                 ["unlink alpha", "apply job profile"], marks=CANDIDATES),
    # Nothing passes approvals to provisioning, so a pin withdrawal is unseen.
    pytest.param("crew", "pin", "edited", None, "served",
                 FINISH, marks=CANDIDATES),
    pytest.param("crew", "pin", "missing", MISSING, "served",
                 ["check beta source"], marks=CANDIDATES),
    pytest.param("job", "pin", "edited", None, "served",
                 JOB_FINISH, marks=CANDIDATES),
    pytest.param("job", "pin", "missing", MISSING, "served",
                 ["apply job profile", "check beta source"], marks=CANDIDATES),
])
def test_provision_alone(kit, monkeypatch, kind, by, how, error, alpha, events):
    world = World(kind, kit, monkeypatch)
    world.withdraw(by)
    world.damage(how)
    seen = world.trace()
    assert attempt(lambda: P.provision(world.card, world.root)) == error
    assert seen == events
    if error is None:
        assert P.missing_kit(world.card, world.root) == [], "the kit check sees no problem either"
    count = len(world.homes)
    assert world.served("alpha") == [ORIGINAL["alpha"] if alpha == "served" else "gone"] * count
    # Beta's links always follow the changed source, never the approved bytes.
    assert world.served("beta") == [EDITED if how == "edited" else "unreadable"] * count


@pytest.mark.parametrize("harness", ["opencode", "claude"])
@pytest.mark.parametrize("by", ["name", pytest.param("pin", marks=CANDIDATES)])
def test_crew_card_with_missing_beta(kit, monkeypatch, harness, by):
    root, _, _, data, _ = kit
    data["mcpServers"] = {}
    if harness == "opencode":
        config = root / "settings/opencode/agent-worker/opencode.json"
        config.parent.mkdir(parents=True)
        config.write_text("{}")
    world = World("crew", kit, monkeypatch, harness=harness)
    target = world.document("alpha").parent
    for home in world.homes:
        assert (home / "alpha").readlink() == target
        (home / "personal").symlink_to(target)

    world.withdraw(by)
    if by == "pin":
        with pytest.raises(ValueError, match="one exact approved"):
            world.verify("alpha")
    world.damage("missing")
    seen = world.trace()
    with pytest.raises(P.ProvisionError) as refusal:
        P.provision(world.card, root)
    assert str(refusal.value) == MISSING
    for home in world.homes:
        assert (home / "personal").readlink() == target
        assert (home / "beta").readlink() == world.document("beta").parent

    if by == "name":
        assert seen == ["unlink alpha", "check beta source"]
        assert world.served("alpha") == ["gone", "gone"]
    else:
        assert seen == ["check beta source"]
        assert world.served("alpha") == [ORIGINAL["alpha"]] * 2
        pytest.xfail("Known gap: withdrawing only the pin leaves both crew links readable")


@CANDIDATES
@pytest.mark.parametrize("how,drift", [("edited", "content mismatch at SKILL.md"),
                                       ("missing", r"missing files \['SKILL.md'\]")])
def test_prior_bytes_survive_but_errors_do_not_name_a_withdrawal(kit, monkeypatch, how, drift):
    world = World("crew", kit, monkeypatch)
    world.withdraw("pin")
    world.damage(how)
    with pytest.raises(ValueError, match="one exact approved") as withdrawn:
        world.verify("alpha")
    with pytest.raises(ValueError, match=drift) as drifted:
        world.verify("beta")
    # A caller must revoke for the first and keep the prior copy for the second,
    # yet only the message text tells them apart.
    assert type(withdrawn.value) is type(drifted.value) is ValueError
    # Held snapshots do not expire: alpha's bytes stay usable after withdrawal.
    assert {name: dict(s.files) for name, s in world.prior.items()} == {
        name: {"SKILL.md": body} for name, body in ORIGINAL.items()}


@pytest.mark.parametrize("kind,by", [
    ("crew", "name"),
    pytest.param("crew", "pin", marks=CANDIDATES),
    pytest.param("job", "name", marks=CANDIDATES),
    pytest.param("job", "pin", marks=CANDIDATES),
])
def test_exposure_after_beta_is_repaired(kit, monkeypatch, kind, by):
    world = World(kind, kit, monkeypatch)
    world.withdraw(by)
    world.damage("missing")
    assert attempt(lambda: P.provision(world.card, world.root))
    world.document("beta").write_bytes(ORIGINAL["beta"])
    error = attempt(lambda: P.provision(world.card, world.root))
    assert error == (PROFILE if (kind, by) == ("job", "name") else None)
    # Repair must preserve retirement by name. Pin withdrawal remains unseen.
    assert set(world.served("alpha")) == {"gone" if by == "name" else ORIGINAL["alpha"]}


@CANDIDATES
@pytest.mark.parametrize("targets,error", [
    (None, PROFILE),
    ({"alpha": "alpha"}, "retired skill receipt does not match job"),
], ids=["absent", "different"])
def test_job_record_that_cannot_vouch_leaves_links(kit, monkeypatch, targets, error):
    # Also the state left by a stop between the receipt and job record writes.
    world = World("job", kit, monkeypatch)
    record = ephemeral.read(world.root, world.card.name)
    if targets is None:
        del record["skill_targets"]
    else:
        record["skill_targets"] = {name: record["skill_targets"][name] for name in targets}
    ephemeral.write(world.root, record)
    world.withdraw("name")
    world.damage("edited")
    assert attempt(lambda: P.provision(world.card, world.root)) == error
    assert world.served("alpha") == [ORIGINAL["alpha"]] * 3


def compose(world, order):
    """Test-only join of the candidates. Returns every error, in order."""
    def verify():
        for name in sorted(world.data["skills"]):
            world.verify(name)

    def revoke():
        # Provisioning understands names only, so a withdrawn pin becomes one.
        for name in set(world.data["skills"]) - {pin.name for pin in world.approved}:
            del world.data["skills"][name]
        P.provision(world.card, world.root)

    if order == "verify":
        return [e for e in [attempt(lambda: (verify(), revoke()))] if e]
    return [e for e in [attempt(revoke), attempt(verify)] if e]


@CANDIDATES
@pytest.mark.parametrize("kind", ["crew", "job"])
@pytest.mark.parametrize("by", ["name", "pin"])
@pytest.mark.parametrize("how", ["edited", "missing"])
@pytest.mark.parametrize("copies", [False, True], ids=["source-links", "copy-links"])
@pytest.mark.parametrize("order", ["verify", "revoke"])
def test_composed_order(kit, monkeypatch, kind, by, how, copies, order):
    world = World(kind, kit, monkeypatch, copies)
    world.withdraw(by)
    world.damage(how)
    errors = compose(world, order)
    assert errors, "beta changed, so some error must surface"
    revoked = set(world.served("alpha")) == {"gone"}
    kept = set(world.served("beta")) == {ORIGINAL["beta"]}
    assert revoked == (order == "revoke")
    assert kept == copies
    assert (revoked and kept) == (order == "revoke" and copies)
