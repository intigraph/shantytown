"""Launch-time request labels for tools which use the Quipu client contract."""
from __future__ import annotations


def environment(card, root=None):
    from . import ephemeral

    from .checkpoint_capture import environment as capture_environment

    item = ""
    task = card.role
    if root is not None and ephemeral.is_ephemeral_name(card.name):
        rec = ephemeral.read(root, card.name)
        if rec is not None:
            task = f"eph-{rec['job']}"
            if rec.get('item'):
                item = rec["item"]
                task += f"-{rec['item']}"
    return {**capture_environment(root, card.name, item),
            'SHANTY_TASK': task, 'QUIPU_TASK': task, 'QUIPU_AGENT': card.name}


def shell(card, root=None):
    import shlex

    return ''.join(f'{key}={shlex.quote(value)} '
                   for key, value in environment(card, root).items())
