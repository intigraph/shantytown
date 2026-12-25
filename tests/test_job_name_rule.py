"""aegis-j91: identity checks accept every name the allocator issues.

A configured `[ephemeral] names` list allocates `eph-review-raptor` and, once a
name is taken, `eph-review-raptor-2`. Hex-only regexes outside ephemeral.py
refused those names (aegis-6b6). One rule now decides: ephemeral.is_job_name.
"""
import re
from pathlib import Path

import pytest

from shantytown import (ephemeral, gate_verdict, job_launch, job_mailbox,
                        job_manifest, job_names, recruit_adapter, recruit_request)

ISSUED = ["eph-review-a1b2c3", "eph-review-raptor", "eph-review-raptor-2"]
REFUSED = ["eph-review-", "eph-review-RAPTOR", "eph-task-raptor", "eph-review-raptor-x",
           "st-eph-review-raptor", None, 7]


@pytest.mark.parametrize("name", ISSUED)
def test_every_issued_review_name_qualifies(name):
    assert ephemeral.is_job_name(name, "review")


@pytest.mark.parametrize("name", REFUSED)
def test_wrong_kind_or_shape_never_qualifies(name):
    assert not ephemeral.is_job_name(name, "review")


def test_list_allocation_output_qualifies(tmp_path):
    names = ("raptor",)
    first = ephemeral.new_name("review", root=tmp_path, names=names)
    assert ephemeral.is_job_name(first, "review")


@pytest.mark.parametrize("module", [gate_verdict, recruit_request, recruit_adapter,
                                    job_manifest, job_mailbox])
def test_each_site_uses_the_shared_rule(module):
    for name in ISSUED:
        assert module._is_job_name(name, "review")
    assert not module._is_job_name("eph-task-raptor", "review")


def test_registered_principal_shape_accepts_list_names():
    for name in ISSUED + ["eph-task-dilo-3"]:
        assert job_launch._NAME.fullmatch(name)
    assert not job_launch._NAME.fullmatch("eph-other-raptor")


def test_only_job_names_spells_out_the_shapes():
    """A second hand-written pattern or prefix test misses a shape again."""
    by_hand = re.compile(r"""eph-(?:\[a-z|\([a-z|]+\)-|[a-z]+-\[)|startswith\(['"]eph-['"]\)"""
                         r"""|glob\(f?['"](?:agent-)?(?:eph-\*|\{(?:eph\.)?PREFIX)""")
    root = Path(ephemeral.__file__).parent
    # These two read REGISTERED slot names, which stay eph-<kind>-<hex>.
    registered = {"job_launch.py", "job_manifest.py"}
    offenders = [p.name for p in root.glob("*.py")
                 if p.name not in registered | {"job_names.py"} and by_hand.search(p.read_text())]
    assert offenders == []


# Per-site checks through each REAL entry point (kelly's review on aegis-j91):
# a site that stops calling the shared rule, or loosens its own check, fails here.
LIST = "eph-review-raptor-2"
WRONG_KIND = "eph-task-raptor"


def _pin(principal):
    return {"public_key": "a" * 64, "principal": principal, "repo": "intigraph/widget",
            "pr": 7, "pr_node": "PR_node7", "head": "b" * 40, "author_agent": "lex"}


@pytest.mark.parametrize("principal", ["eph-review-a1b2c3", "eph-review-raptor", LIST])
def test_gate_verdict_job_pin_accepts_issued_review_names(principal):
    assert gate_verdict.valid_job_pin("st-job-verifier." + principal, _pin(principal))


@pytest.mark.parametrize("principal", [WRONG_KIND, "eph-review-RAPTOR", "eph-merge-a1b2c3"])
def test_gate_verdict_job_pin_refuses_other_names(principal):
    assert not gate_verdict.valid_job_pin("st-job-verifier." + principal, _pin(principal))


def _report(signer):
    from shantytown.deployment_values import ontology_base
    return {"kind": "report", "verdict": "approve", "summary": "ok",
            "review": {"record": ontology_base() + "gate_approval." + "c" * 32,
                       "head": "d" * 40, "signer": signer}}


@pytest.mark.parametrize("name", ["eph-review-a1b2c3", LIST])
def test_job_mailbox_report_accepts_issued_review_signer(name):
    assert job_mailbox.payload(_report("st-job-verifier." + name))


@pytest.mark.parametrize("signer", [
    "st-job-verifier." + WRONG_KIND,
    "x" * len("st-job-verifier.") + LIST,          # 16 junk chars, then a valid name
    LIST,                                           # no verifier prefix at all
    "st-job-verifierX" + LIST,
])
def test_job_mailbox_report_refuses_other_signers(signer):
    from shantytown.actor_identity import IdentityError
    with pytest.raises(IdentityError, match="review proof"):
        job_mailbox.payload(_report(signer))


@pytest.mark.parametrize("name", ["eph-task-a1b2c3", "eph-task-dilo-3", LIST])
def test_job_launch_manifest_name_gate_admits_issued_names(name):
    from shantytown.actor_identity import IdentityError
    # The name gate is the FIRST check; an admitted name fails later, on the schema.
    with pytest.raises(IdentityError, match="schema"):
        job_launch.validate_manifest({}, name)


@pytest.mark.parametrize("name", ["eph-other-raptor", "eph-task-RAPTOR", "st-eph-task-x1", None])
def test_job_launch_manifest_name_gate_refuses_other_names(name):
    from shantytown.actor_identity import IdentityError
    with pytest.raises(IdentityError, match="invalid registered job principal"):
        job_launch.validate_manifest({}, name)
    with pytest.raises(IdentityError, match="invalid registered job principal"):
        job_launch.load(name)
