"""aegis-j91: identity checks accept every name the allocator issues.

A configured `[ephemeral] names` list allocates `eph-review-raptor` and, once a
name is taken, `eph-review-raptor-2`. Hex-only regexes outside ephemeral.py
refused those names (aegis-6b6). One rule now decides: ephemeral.is_job_name.
"""
import re
from pathlib import Path

import pytest

from shantytown import (ephemeral, gate_verdict, job_launch, job_mailbox,
                        job_manifest, recruit_adapter, recruit_request)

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


def test_no_hex_only_job_name_regex_remains():
    """A new hex-only check would refuse list names again."""
    hex_only = re.compile(r"eph-[a-z|()]+-\[0-9a-f\]\{6\}")
    root = Path(ephemeral.__file__).parent
    # incident_review/incident_task are fixed by intigraph/shantytown#1280.
    allowed = {"ephemeral.py", "incident_review.py", "incident_task.py"}
    offenders = [p.name for p in root.glob("*.py")
                 if p.name not in allowed and hex_only.search(p.read_text())]
    assert offenders == []
