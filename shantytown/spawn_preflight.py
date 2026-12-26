"""Cheap launch-readiness checks; never grants publication or credential authority.

# arming: library -- called before spawn can release a retry, queue or launch.
"""
import os
from pathlib import Path
import re
import shlex
import shutil
import stat

from .ephemeral import PassingText, Refused

class GovernorExclusion(str):
    """A measured optional-work exclusion, never an account/capacity refusal."""


class GovernorHold(GovernorExclusion, PassingText):
    """An exclusion by the usage tier: it ends when usage falls."""


class FloorHold(GovernorHold):
    """A priority floor's answer. It judges one item, so it says nothing about
    the next ticket of the harness: a floor-held task used to close the lane for
    a review that the governor admits."""


GATES = ('credential', 'publication', 'governor')


def overrides(args, inherited=None):
    result = dict(inherited or {})
    for gate in (*GATES, 'red-base', 'landed', 'done', 'host'):
        value = getattr(args, 'despite_' + gate.replace('-', '_'), None)
        if value is not None:
            if not value.strip():
                raise Refused(f'--despite-{gate} needs a nonempty REASON')
            result[gate] = value.strip()
    # Not a --despite-* gate: it marks the job as the one sent to free disk,
    # which alone may launch below the disk floor (ephemeral.reclaims).
    value = getattr(args, 'reclaim', None)
    if value is not None:
        if not value.strip():
            raise Refused('--reclaim needs a nonempty REASON')
        result['reclaim'] = value.strip()
    return result


def admit(gate, reason, exceptions):
    if reason and gate not in exceptions:
        raise Refused(f'{gate} preflight: {reason}; --despite-{gate} REASON')


def credential_presence(rows, *, environ=None):
    """Only declared job deliveries. No credential file opens or resolvers.

    Stat proves a nonempty regular file exists, not its contents or validity.
    A command source can prove only its executable exists; the payload is UNKNOWN.
    Actual delivery still resolves and validates every credential at launch.
    """
    env = os.environ if environ is None else environ
    missing, unknown = [], []
    for row in rows:
        if 'jobs' not in row['to']:
            continue
        kind, reference = row['source'].split(':', 1)
        if kind == 'env':
            present = bool(env.get(reference))
        elif kind == 'file':
            try:
                info = Path(reference).lstat()
                present = stat.S_ISREG(info.st_mode) and info.st_size > 0
            except OSError:
                present = False
        else:
            present = shutil.which(shlex.split(reference)[0], path=env.get('PATH', os.defpath)) is not None
            if present:
                unknown.append(row['name'])
        if not present:
            missing.append(row['name'])
    return ('required credential source absent: ' + ', '.join(missing) if missing else '', unknown)


def publication_readiness(req, *, api, root, checkout=None):
    """Check publication policy and the real target-visibility guard.

    Configuration and target visibility are knowable; unwritten changes are not.
    The publish-time content/range guard remains mandatory even after an override.
    A transport/visibility failure is UNKNOWN rather than a deterministic denial.
    """
    from . import config, publication_providers, publication_text
    try:
        cfg = config.load(root)
        for pattern in cfg.publication_denylist.values():
            re.compile(pattern)
    except (OSError, ValueError, re.error):
        return 'publication guard configuration unreadable', None
    try:
        provider = publication_providers.provider_for(req.forge)
    except publication_text.Refused:
        return "unsupported publication forge", None
    try:
        info = publication_text.read_target(api, req.repo, forge=req.forge)
    except publication_text.Refused as error:
        return '', str(error).removeprefix("publication refused: ") + " (publication readiness UNKNOWN)"
    except Refused:
        return '', 'target metadata read failed (publication readiness UNKNOWN)'
    try:
        if publication_providers.read_only(info, req.repo):
            return "target repository is archived or a read-only mirror", None
        return provider.writer_permission(req, info, root=root, cfg=cfg, checkout=checkout)
    except (OSError, ValueError, RuntimeError, Refused):
        return '', 'target visibility or publication guard readiness UNKNOWN'
