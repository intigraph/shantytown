"""Launch-time request labels for tools which use the Quipu client contract."""
from __future__ import annotations


def environment(card, root=None):
    from . import ephemeral

    task = card.role
    if root is not None and ephemeral.is_ephemeral_name(card.name):
        rec = ephemeral.read(root, card.name)
        if rec is not None:
            task = f"eph-{rec['job']}"
            if rec.get('item'):
                task += f"-{rec['item']}"
    return {'SHANTY_TASK': task, 'QUIPU_TASK': task, 'QUIPU_AGENT': card.name}


def shell(card, root=None):
    import shlex

    return ''.join(f'{key}={shlex.quote(value)} '
                   for key, value in environment(card, root).items())
