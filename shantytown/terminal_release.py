"""Free the slot of an ended job whose evidence never verified, and nothing else.

A scoped job that fails its check before disposal stays ENDING on purpose, so its
workspace and proof survive. It also keeps an agent slot, with no way out. This
records one operator decision that the slot may be reused. It never disposes of
evidence, never changes the result or the verifier's receipt, and never makes the
job count as verified, finalized or done.

The audit and the freed slot are one ledger write: `released` reads the audit
itself, so capacity cannot be freed without a durable record of who and why.
"""
import hashlib
import json
from pathlib import Path

from .terminal_verification import OUTCOMES, _binding

FIELD = "terminal_release"
# Every recorded outcome except the one that lets ordinary teardown finish.
RETAINED = (set(OUTCOMES.values()) - {"verified"}) | {
    "unknown", "scope-mismatch", "unsafe-input", "unsafe-adapter"}
REASON_MAX = 2000


def proof_of(rec):
    """Identity of exactly what an operator reviewed: job, result and receipt."""
    binding, receipt = _binding(rec), rec.get("terminal_verification")
    if (binding is None or not isinstance(receipt, dict) or receipt.get("binding") != binding
            or receipt.get("state") not in RETAINED):
        return None
    body = dict(job=rec["name"], item=rec["item"], receipt=receipt)
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def released(rec):
    """Whether this row's slot is free. Any doubt keeps the slot held."""
    from . import ephemeral as eph
    audit = rec.get(FIELD)
    if not isinstance(audit, dict) or rec.get("state") != eph.ENDING:
        return False
    try:
        proof = proof_of(rec)
    except (KeyError, TypeError, ValueError):
        return False
    return (proof is not None and audit.get("proof") == proof
            and all(isinstance(audit.get(k), str) and audit[k] for k in ("actor", "reason"))
            and type(audit.get("at")) in (int, float))


def _eligible(rec, name):
    """The proof identity of a proven ended, retained job, or a refusal."""
    from . import ephemeral as eph
    if rec is None:
        raise eph.Refused(f"no ephemeral job named {name}")
    if "terminal_scope" not in rec or rec.get("state") != eph.ENDING:
        raise eph.Refused(f"{name} is not an ending job with retained terminal evidence")
    if "uid_binding" in rec or rec.get("mini"):
        # Their termination and stores are proven by other machinery.
        raise eph.Refused(f"{name} has a protected UID or mini; its slot is not released here")
    if (rec.get("terminal_verification") or {}).get("state") == "verified":
        raise eph.Refused(f"{name} is verified; let ordinary teardown finish it")
    proof = proof_of(rec)
    if proof is None:
        raise eph.Refused(f"{name} has no recorded check of its current result; slot retained")
    return proof


def _evidence(rec):
    trees = [rec.get("workspace"), *(t.get("workspace") for t in rec.get("worktrees") or [])]
    return list(dict.fromkeys(t for t in trees if t))


def _hold(tree, name):
    """Lock a git worktree, so no other sweeper's `worktree remove` can take it.

    Reapers outside the controller judge a tree by its git state and never read
    the job's ledger row. A locked tree refuses removal, even with one --force.
    """
    from . import ephemeral as eph
    from .event_cleanup import git
    if not (Path(tree) / ".git").is_file():
        return                      # not a linked worktree: nothing removes it that way
    git("-C", tree, "worktree", "lock", "--reason", f"st: retained evidence of {name}", tree)
    # An earlier interrupted release leaves the lock in place, so read the result.
    where = git("-C", tree, "rev-parse", "--path-format=absolute", "--git-path", "locked")
    if where.returncode or not Path(where.stdout.strip()).is_file():
        raise eph.Refused("retained workspace could not be locked; slot retained")


def release(root, name, *, proof, actor, reason, session_exists, now, in_use=None,
            dry_run=False):
    """Record the release. Returns (record, proof, created). Caller proved authority."""
    from . import ephemeral as eph
    from .event_cleanup import in_use as tree_in_use
    in_use = tree_in_use if in_use is None else in_use
    if not eph.is_ephemeral_name(name):
        raise eph.Refused("an exact ephemeral job name is required")
    # Serializes with the check, disposal and commit of the same job's teardown.
    with eph._teardown_lock(root, name):
        rec = eph.read(root, name)
        current = _eligible(rec, name)
        if not dry_run:
            if not isinstance(actor, str) or not actor.strip():
                raise eph.Refused("releasing a slot needs a named actor for the audit")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_MAX:
                raise eph.Refused(f"--reason must hold 1 to {REASON_MAX} characters")
            if proof != current:
                raise eph.Refused("--proof does not match the retained evidence; "
                                  "inspect it again with --dry-run")
            actor, reason = actor.strip(), reason.strip()
            if FIELD in rec:
                old = rec[FIELD]
                if released(rec) and (old["actor"], old["reason"]) == (actor, reason):
                    return rec, current, False
                raise eph.Refused(f"{name} already has a different release record; it is kept")
        if session_exists is None or session_exists(f"st-{name}") is not False:
            raise eph.Refused("job termination unproven; slot retained")
        evidence = _evidence(rec)
        for tree in evidence:
            if not Path(tree).is_dir():
                raise eph.Refused("retained workspace is missing; slot retained")
            if in_use(Path(tree)) is not False:
                raise eph.Refused("retained workspace is in use or unreadable; slot retained")
        if dry_run:
            return rec, current, False
        for tree in evidence:
            _hold(tree, name)
        with eph.lock(root):
            fresh = eph.read(root, name)
            if _eligible(fresh, name) != current or FIELD in fresh or _evidence(fresh) != evidence:
                raise eph.Refused("terminal evidence changed; slot retained")
            fresh[FIELD] = dict(proof=current, actor=actor, reason=reason, at=now,
                                verification=fresh["terminal_verification"]["state"],
                                evidence=evidence)
            eph.write(root, fresh)
            saved = eph.read(root, name)
        if not released(saved):
            raise eph.Refused("release record did not read back; slot state UNKNOWN")
        return saved, current, True
