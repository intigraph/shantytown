"""How large a job's first message was, and which wording it was built from.

Sizes and hashes only: the message itself is never stored here.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
from importlib import import_module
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


# Where st's fixed wording lives. tests/test_launch_prompt.py walks from the
# prompt builder and fails when a text it uses is missing from these two lists.
CONSTANTS = (
    "ephemeral._REPORT_RULE", "ephemeral._COMMON", "ephemeral._BOUND_COMMON", "ephemeral._STACK_BOUNDARY_REVIEW",
    "ephemeral._BUILD_HOLD", "ephemeral.REGRESSION_PASS", "ephemeral._TASK_VALIDATION", "ephemeral._JOBS", "ephemeral._PR_TRIAGE",
    "ephemeral._PROTECTED_TRIAGE", "ephemeral._SLIM_TASK", "ephemeral._SLIM_REPORT",
    "ephemeral.TEST_DEPS_LINE", "ephemeral.WORKER_READ_GUIDANCE", "ephemeral.VERDICTS",
    "read_only_job._JOB", "read_only_job._BRIEF_OPEN", "read_only_job._BRIEF_CLOSE",
    "alert_triage_job.CONTRACT", "job_context.COMMENTS_UNREAD", "stale_draft.FINISH_TASK",
    "review_scope.IN", "review_scope.OUT", "read_only_job.VERDICTS", "ephemeral.ROOT_REFUSED",
    "ephemeral.ROOT_STOP", "job_ssh.START_TEXT", "entities_used.BRIEF",
    "refused_steps.REFUSED_STEP", "refused_steps.WRITE_FILES",
)
WRITERS = (
    "cli._spawn_job_prompt", "refused_steps.start_text",
    "cli._spawn_prompt_text", "cli._spawn_main_red_prompt", "ephemeral.prompt",
    "ephemeral.report_args", "ephemeral.report_instruction", "ephemeral.report_file",
    "ephemeral.task_pr_metadata", "ephemeral._bounds_prompt", "ephemeral._item_block",
    "ephemeral._boundary_read", "ephemeral._directive_read",
    "ephemeral.validation_command", "read_only_job.job_text",
    "ephemeral.landing_guidance", "ephemeral.main_check_guidance", "ephemeral.main_check_command",
    "read_only_job.brief_block", "pr_events.thread_prompt", "pr_events.queue_failure_prompt",
    "alert_triage_job.alert_contract", "alert_triage_job.frozen_prompt", "mini_dispatch.proposal_instructions",
    "bound_haul.instructions", "bound_haul.brief", "review_scope.prompt", "job_context.render",
    "job_context.render_comments", "job_context.render_lead_comments", "job_context.render_haul_checkpoint",
    "stale_draft.prompt_addendum", "grants.briefing", "job_item_status.instructions",
    "job_ssh.start_text", "job_tools.profile_brief",
)


def _resolve(name):
    module, attribute = name.split(".")
    return getattr(import_module(f"{__package__}.{module}"), attribute)


@lru_cache(maxsize=1)
def template_sha256() -> str:
    """Hash of st's fixed prompt wording, read from the code that is running.

    Covers the templates and the functions that write fixed sentences around
    them. Text from the item, the brief or the graph is not part of it.
    """
    wording = [[[name, _resolve(name)] for name in CONSTANTS],
               [[name, list(_literals(_resolve(name).__code__))] for name in WRITERS]]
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


def record_composer(root, job: dict, screen: str, state: str, look: int, gate: str) -> None:
    """Retain just the final pre-send observation, including on timeout."""
    from . import ephemeral as eph, triage
    from .tmux import _codex_submission_busy
    try:
        lines = screen.splitlines()
        trimmed = len(triage._trimmed_input_lines(screen))
        limit = triage.CODEX_CONFLICT_ROWS
        # A capture includes history and can omit trailing spaces. Its longest
        # row measures observed characters, never the allocated pane width.
        width = max((len(triage.strip_attrs(row)) for row in lines), default=0)
        observation = {
            "gate": gate, "look": look,
            "rows": min(len(lines), 65535), "max_row_chars": min(width, 65535),
            "trimmed_rows": min(trimmed, 65535),
            "window_start": min(max(0, trimmed - limit), 65535),
            "clipped": trimmed > limit,
            "styled": bool(triage._SGR.search(screen)),
            "busy": _codex_submission_busy(screen), "absent": state == triage.INPUT_ABSENT,
        }
        reason = triage.composer_refusal(screen, state) if gate == "refused" else None
        with eph.lock(root):
            rec = eph.read(root, job["name"])
            if rec is not None and rec["spawned_at"] == job["spawned_at"]:
                rec["startup_composer"] = observation
                if reason is not None:
                    rec["startup_composer_refusal"] = reason.value
                eph.write(root, rec)
    except Exception:  # noqa: BLE001 -- diagnostics must never change delivery
        pass
