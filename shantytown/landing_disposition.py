"""Whether the administrator's own signature ends a decision hold for one head.

# arming: library -- asked by hold_release.unreleased for a hold of kind decision.

A comment on the work item used to be enough when its author was recorded as a
manager. The writer of a comment chooses that name, and where all agents share one
Unix user and one signing key, the key proves the host and not the person. So any
job could write the line that ended the hold which a person had to decide about.

The only evidence here is a native signed receipt, checked by
decision_execution.verify_receipt under a policy that root owns. The signature
covers the work item and the whole option text, and that text names the forge,
repository, pull request and full head. The comment that the executor writes only
points to the receipt. Nobody has to trust its author, and a copy proves nothing new.

Without such a policy nothing can be proved, and the hold stays. That is the
ordinary state of a host, so the line that says it also names the way out.

Not signed is the time at which the receipt was recorded. The store that the policy
names says it; the signature covers only the deadline before which it was recorded.
"""
from __future__ import annotations

from datetime import datetime
import re
import time
from typing import NamedTuple

from . import decision_execution as de, publication_providers as providers

#: The first line of a comment. Only the whole line counts. The executor puts its
#: own words in front of the signed option.
_LINE = re.compile(r'(?:Operator ruling: )?Landing disposition: (\S+) (\S+)#([1-9][0-9]*)@([0-9a-f]{40}) '
                   r'(may land|withdrawn)')
_POINTER = re.compile(r'^Answer receipt: (\S+)$', re.MULTILINE)
#: Each one is a read of the store, and anybody can write such a comment.
_MOST = 4

BY_ADMINISTRATOR = ('let the administrator decide, and use the normal reviewed merge path directly; '
                    'no gate, review or check is skipped there')


class Missing(NamedTuple):
    """Why no disposition counts, and what helps. `person`: reading again changes nothing."""
    why: str
    action: str
    unknown: bool = False
    person: bool = True


class Unverifiable(Exception):
    """This host cannot prove who wrote a disposition."""


def line(ev, what='may land'):
    return f"Landing disposition: {ev.get('forge') or providers.DEFAULT} {ev['repo']}#{ev['pr']}@{ev['head']} {what}"


def _time(value):
    at = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if at.tzinfo is None:
        raise ValueError('a time without a zone')
    return at.timestamp()


def _policy(tracker, role_of):
    """The root policy that gives exactly one key to the current administrator."""
    from . import gate_verdict
    policy = de.load_policy()
    if policy is None:
        raise Unverifiable('no enabled root-owned policy gives a key to the administrator')
    if not policy.administrator:
        raise Unverifiable('the root-owned policy does not say that its key is the key of the administrator')
    if role_of(policy.administrator) != 'administrator':
        raise Unverifiable('the root-owned policy names somebody who is not the administrator now')
    # The signer keys of this host serve every agent on it. Pinned here by mistake,
    # one of them would let each of these agents sign as the administrator.
    pins = gate_verdict.trusted_signers()
    if not pins and gate_verdict.TRUSTED_SIGNERS_PATH.exists():
        raise Unverifiable('the signer keys that the agents share could not be read')
    shared = {pin['public_key'] if isinstance(pin, dict) else pin for pin in pins.values()}
    if any(policy.cose_key.endswith(key) for key in shared):
        raise Unverifiable('the key in the root-owned policy also serves other agents')
    if not callable(getattr(tracker, 'prove_store', None)):
        raise Unverifiable('this tracker keeps no signed choices')
    de.require_store(tracker, policy)
    return policy


def missing(ev, item, read, newest, *, tracker, role_of, now=None):
    """None when the administrator's signed choice lands this head, else Missing.

    `read()` gives the complete comments of `item` as (text, row), oldest first, and
    `newest` is the time of the newest hold. Without a policy nothing is read."""
    try:
        policy = _policy(tracker(), role_of)
    except Exception as error:  # noqa: BLE001 - an unproved author is never the administrator
        known = isinstance(error, Unverifiable)
        text = str(error) if known else f'the policy could not be used ({type(error).__name__}: {str(error)[:120]})'
        return Missing(f'who wrote a disposition cannot be verified here: {text}', BY_ADMINISTRATOR, not known)
    action = f'let the administrator sign the choice "{line(ev)}" on a decision card of {item or "the work item"}'
    try:
        if not item:
            raise LookupError('the record of the hold names no work item')
        rows = read()
    except Exception as error:  # noqa: BLE001 - an unread disposition is none
        return Missing(f'the disposition could not be read ({type(error).__name__}: {str(error)[:120]})',
                       action, True, False)
    withdrawn, pointers, why = None, {}, 'the work item has no disposition for this head'
    for text, row in rows:
        match = _LINE.fullmatch(text.split('\n', 1)[0].rstrip())
        if not match:
            continue
        if line(ev, match[5]) != match[0].removeprefix('Operator ruling: '):
            why = 'the work item has no disposition for this head; there is one for another pull request or head'
        elif match[5] == 'withdrawn':
            # Needs no proof, since it can only hold. Without a time it ends every one.
            try:
                at = _time(row.get('created_at'))
            except (AttributeError, ValueError):
                at = float('inf')
            withdrawn = at if withdrawn is None else max(withdrawn, at)
        elif len(found := _POINTER.findall(text)) == 1:
            # A changed copy of a good comment must not take its place.
            pointers[found[0]] = [*pointers.pop(found[0], []), text]
        else:
            why = 'the disposition for this head has no signed receipt, and the name of its author proves nothing'
    unread = ''
    for receipt, texts in list(pointers.items())[-_MOST:]:
        try:
            reply = de._port(policy.server).receipt(receipt.removeprefix(de.RECEIPT))
        except Exception as error:  # noqa: BLE001 - another receipt can still prove it
            unread = f'the signed receipt could not be read ({type(error).__name__}: {str(error)[:120]})'
            continue
        try:
            choice = de.verify_receipt(reply, receipt, policy)
        except Exception as error:  # noqa: BLE001 - malformed is as unproved as refused
            why = f'the signature under the disposition is not proved ({str(error)[:120]})'
            continue
        at = _time(choice.recorded_at)
        # The first line of these texts names this head, so equal words sign this head.
        if choice.item != item or de.ruling(choice) not in texts:
            why = 'the signed receipt is for another choice than the comment says'
        elif at > (time.time() if now is None else now):
            why = 'the signed disposition has a time that is still to come'
        elif at <= newest:
            why = 'the signed disposition is older than the newest hold'
        elif withdrawn is not None and at <= withdrawn:
            why = 'the disposition for this head was withdrawn'
        else:
            return None
    return Missing(unread or why, action, bool(unread), not unread)
