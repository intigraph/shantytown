"""How large a job's first message was, and which wording it was built from.

Sizes and hashes only: the message itself is never stored here.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json


def _literals(code):
    """The string constants of a function, nested functions included, in order."""
    for const in code.co_consts:
        if isinstance(const, str):
            yield const
        elif isinstance(const, tuple):
            yield from (c for c in const if isinstance(c, str))
        elif hasattr(const, "co_consts"):
            yield from _literals(const)


@lru_cache(maxsize=1)
def template_sha256() -> str:
    """Hash of st's fixed prompt wording, read from the code that is running.

    Covers the templates and the functions that write fixed sentences around
    them. Text from the item, the brief or the graph is not part of it.
    """
    from . import alert_triage_job, cli, ephemeral, pr_events, read_only_job
    templates = {name: getattr(ephemeral, name) for name in (
        "_COMMON", "_BOUND_COMMON", "_STACK_BOUNDARY_REVIEW", "_BUILD_HOLD", "_TASK_VALIDATION",
        "_JOBS", "_PR_TRIAGE", "_PROTECTED_TRIAGE", "_SLIM_TASK", "_SLIM_REPORT", "TEST_DEPS_LINE")}
    templates["read_only"] = [read_only_job._JOB, read_only_job._BRIEF_OPEN, read_only_job._BRIEF_CLOSE]
    templates["alert"] = alert_triage_job.CONTRACT
    writers = (ephemeral.prompt, ephemeral.task_pr_metadata, ephemeral._bounds_prompt,
               ephemeral._item_block, read_only_job.job_text, pr_events.thread_prompt,
               alert_triage_job.frozen_prompt, cli._spawn_main_red_prompt)
    wording = [templates, [[f.__name__, list(_literals(f.__code__))] for f in writers]]
    return hashlib.sha256(json.dumps(wording, sort_keys=True).encode()).hexdigest()


def measure(text: str) -> dict:
    from . import __version__, deployed_sha
    return {"bytes": len(text.encode("utf-8", "surrogatepass")),
            "st": f"{__version__} ({deployed_sha()})",
            "template_sha256": template_sha256()}


def record(root, name: str, text: str) -> None:
    """Keep the measurement on the job record. It must never stop a launch."""
    from . import ephemeral as eph
    try:
        measured = measure(text)
        with eph.lock(root):
            rec = eph.read(root, name)
            if rec is not None:
                rec["launch_prompt"] = measured
                eph.write(root, rec)
    except Exception:  # noqa: BLE001 -- an absent field reads as "not measured"
        pass
