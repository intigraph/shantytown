"""Local receipts for review writes that may outlive the reporting job."""
import hashlib
import json
import secrets

from . import publication_providers as providers


def claim(root, rec, head, verdict, *, body=None, native=False, dismissed_id=None):
    """Reserve before sending. A crash leaves UNKNOWN, never permission to resend."""
    from . import ephemeral as eph
    target = [providers.for_record(rec).name, rec["repo"].casefold(), int(rec["pr"]),
              head, "review" if native else "comment"]
    key = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    path = eph.ledger_dir(root) / "review-publications" / key
    # Only the redacted public body distinguishes blockers. Private follow-ups
    # and approval notes must never turn a replay into another comment.
    slot = "" if native or verdict == "approve" else hashlib.sha256(body.encode()).hexdigest()
    with eph.lock(root):
        try:
            previous = eph._read_record(root, path, trusted=True)
        except FileNotFoundError:
            previous = None
        receipts = {}
        if previous is not None and previous["verdict"] == verdict:
            if "receipts" in previous:
                receipts = previous["receipts"]
            elif not slot or previous["outcome"]["state"] != "posted":
                # Older receipts lack a body. Never retry an ambiguous write.
                receipts[slot] = previous
        if slot in receipts:
            prior = receipts[slot]["outcome"]
            # Another job may have replaced the dismissed review during the GET.
            if not (native and dismissed_id is not None and prior["state"] == "posted"
                    and prior["id"] == dismissed_id):
                return None, prior
        attempt = secrets.token_hex(16)
        receipts[slot] = {"attempt": attempt, "outcome": {"state": "unknown", "error": "unconfirmed"}}
        eph._write_record(root, path, {"verdict": verdict, "receipts": receipts})
    return (path, slot, attempt), None


def confirm(root, reservation, outcome):
    from . import ephemeral as eph
    path, slot, attempt = reservation
    with eph.lock(root):
        current = eph._read_record(root, path, trusted=True)
        # A late reply must not replace a changed verdict, even after two flips.
        receipt = current["receipts"].get(slot)
        if receipt and receipt["attempt"] == attempt:
            receipt["outcome"] = outcome
            eph._write_record(root, path, current)


def replay_note(outcome):
    if outcome["state"] == "posted":
        return f"forge verdict comment already posted {outcome.get('url') or ''}".rstrip()
    return "forge verdict comment acknowledgement UNKNOWN: not sent again"
