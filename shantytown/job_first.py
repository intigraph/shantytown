"""Tell standing crew to turn work into ephemeral jobs, in one voice.

Every injected text used to say "execute", because it was written before a pool
existed. A crew agent read that at each session start, after each compaction and
at each stop, and did by hand what a job could do beside three others. The
wording lives here so the startup, stop, haul and tend texts cannot drift apart.

Two facts gate it, and both fail toward the old text. The deployment must
declare a pool: the built-in `max_agents` is not a declaration, and advice to
use a pool nobody set up is advice every session fails to follow. And only
JOB_MANAGERS may spawn, so any other role is told to ask its lead rather than
given a command that refuses it.
"""
from __future__ import annotations

from .ephemeral import JOB_MANAGERS, is_ephemeral_name

BY_HAND = "Do by hand only what improves your lane or what no job can do."
OWN_ITEM = ("Finish your own item yourself; a job cannot start other jobs "
            "or hand its item on.")


def pool(root) -> bool:
    """Did this deployment declare an ephemeral pool that may launch jobs?"""
    if not root:
        return False        # no deployment to have declared one
    from . import config
    cfg, error = config.load_or_default(root)
    return not error and cfg.ephemeral.declared and cfg.ephemeral.max_agents > 0


def _read_labels(item) -> list[str]:
    labels = item.get("labels") if isinstance(item, dict) else getattr(item, "labels", ())
    return [v.strip().lower() for v in (labels or ()) if isinstance(v, str) and v.strip()]


def no_job_reason(item) -> str:
    """Why no task job can do `item` (a WorkItem or a board row), or "".

    Measured: a lead's standing item (its duty: keep the pool full, own job
    results) carries `no-repo` and never closes, and every turn the lead ended
    on it blocked the administrator with "start a job for ITEM". A job needs a
    repository, so the advice could only start a job that cannot finish.

    Only the state work_labels calls exempt counts. An item that merely lacks
    a repository label is "unclassified": a job can still do it with --repo,
    and treating it as no-repo dropped its holder's stops for good. That case
    is lacks_repo_label, shown rather than consumed.

    "" also when the labels were not read: an empty label set is no evidence,
    and a stop that used to say "start a job" keeps saying it."""
    from .work_labels import _repo_state
    labels = _read_labels(item)
    if labels and _repo_state(set(labels)) == "exempt":
        return "labelled no-repo"
    return ""


def lacks_repo_label(item) -> bool:
    """Was the item read with labels and does none name a repository (no
    repo: or project: with a value, and no no-repo either)? Such an item is
    doable once labelled, so its stops are shown, once per state."""
    labels = _read_labels(item)
    if not labels or "no-repo" in labels:
        return False
    return not any(v.split(":", 1)[1].strip() for v in labels
                   if v.startswith(("repo:", "project:")))


def apply_ready(root) -> bool:
    """May this deployment start an apply job? Spawn refuses one unless unattended
    jobs are on and their UID is declared ready. An omitted `unattended` inherits
    the administrator card, which is not read here, so it counts as off: naming a
    job kind that spawn refuses costs every reader a failed command."""
    if not pool(root):
        return False
    from . import config
    policy = config.load_or_default(root)[0].ephemeral
    return policy.unattended is True and policy.unattended_uid_ready


def command(item: str = "<item>") -> str:
    return f"`st agent spawn --ephemeral --job task --item {item} --repo OWNER/NAME`"


def start(role: str, item: str = "<item>", *, apply: bool = False) -> str:
    """How this role gets a job started for `item`. `apply` is apply_ready."""
    if role in JOB_MANAGERS:
        text = f"{command(item)} for a build or a fix, `--job review --pr N` for a review"
        return text + (", `--job apply --ref SHA --limit GROUP --tags TAGS` for an install"
                       if apply else "")
    return f"ask your lead (`st inbox -d <lead> 'start a job for {item}'`)"


def hint(root, card, item: str) -> str:
    """What to do with a held item instead of executing it, or "" for the old text."""
    if card is None or is_ephemeral_name(card.name) or not pool(root):
        return ""
    return (f"Turn {item} into an ephemeral job: {start(card.role, item, apply=apply_ready(root))}. "
            f"Start independent items at the same time. {BY_HAND} If a job already has "
            "it, leave it to that job.")
