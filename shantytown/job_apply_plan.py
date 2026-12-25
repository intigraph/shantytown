"""What a dry-run apply job would do on this host, and the gate that stops it.

A refused `--dry-run` used to print one line: an operator on a Mac, which has no
protected job UID, learned only that the apply could not run here, and a crew
member then re-derived the ref, the probe and the order of steps by hand
before each activation. The plan names them so the hand-off needs no guessing.
It reads only; it never runs a probe, a dispatcher or sudo.
"""
from __future__ import annotations

import shlex
import sys

# The protected launcher switches UID through `sudo -n` and checks the job with
# Linux peer credentials. A Mac has neither for apply, and on a Mac sudo is not
# a step a job may take, so the real run is refused before any sudo is spawned.
MAC_REFUSAL = ("apply on macOS is refused before any sudo: the protected launcher "
               "needs sudo and Linux peer credentials; no Mac setting is changed")


def mac(platform=None):
    return (platform or sys.platform) == "darwin"


def _argv(argv):
    return shlex.join(argv) if argv else None


def lines(req, *, host, policy=None, policy_unknown=None, refusal=None, platform=None):
    """The plan as printed lines. `policy` is the frozen apply object, if known."""
    platform = platform or sys.platform
    scope = ["--limit", req.limit, "--tags", req.tags, "--ref", req.head, "--identity", "scoped"]
    out = [f"  apply plan (dry run): {req.repo} at {req.head} (current merged main, proved)",
           f"  host: {host} ({platform}); target group {req.limit}, tags {req.tags}"]
    if policy:
        verify = _argv(policy.get("verify"))
        guard = _argv([*policy["guard"], *scope]) if policy.get("guard") else None
        dispatcher = policy.get("dispatcher")
        out.append(f"  before numbers: {verify}, recorded before any change")
        steps = [f"guard {guard}" if guard else None, f"before {verify}",
                 f"stage {_argv(policy['stage'])}" if policy.get("stage") else None,
                 f"rehearsal {_argv([dispatcher, *scope, '--dry-run'])}",
                 f"apply {_argv([dispatcher, *scope, '--confirm'])}",
                 f"verify {verify}"]
        out.append("  steps: " + "; ".join(s for s in steps if s))
        out.append(f"  verify step: {verify}, compared with the before numbers")
    else:
        why = policy_unknown or "no frozen apply policy matches this request"
        out.append(f"  before numbers: UNKNOWN ({why})")
        out.append(f"  verify step: UNKNOWN ({why})")
    if mac(platform):
        out.append("  Mac rule: no sudo; a refused step stops the job and is reported; "
                   "no Mac setting is changed")
    out.append(f"  real run: REFUSED ({refusal})" if refusal else
               "  real run: gated by the apply guard and the dispatcher's own holds")
    out.append("  stopped: dry run; nothing was run")
    return out
