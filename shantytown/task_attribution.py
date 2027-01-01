"""Launch-time request labels for tools which use the Quipu client contract."""
from __future__ import annotations


def class_environment(kind):
    from .job_profiles import KINDS

    # A job name or item here would create a metrics series per launch.
    return {'QUIPU_AGENT_CLASS': f'eph-{kind}'} if kind in KINDS else {}


def environment(card, root=None):
    from . import ephemeral

    from .checkpoint_capture import environment as capture_environment

    item = ""
    kind = None
    task = card.role
    tests = {}
    if root is not None and ephemeral.is_ephemeral_name(card.name):
        rec = ephemeral.read(root, card.name)
        if rec is not None:
            from .test_share import job_environment
            tests = job_environment(rec)
            kind = rec.get('job')
            task = f"eph-{kind}" if kind else card.role
            if rec.get('item'):
                item = rec["item"]
                task += f"-{rec['item']}"
    return {**capture_environment(root, card.name, item), **class_environment(kind), **tests,
            'SHANTY_TASK': task, 'QUIPU_TASK': task, 'QUIPU_AGENT': card.name}


def shell(card, root=None):
    import shlex

    return ''.join(f'{key}={shlex.quote(value)} '
                   for key, value in environment(card, root).items())
