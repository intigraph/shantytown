"""One automatic-lifecycle fence for revision-sensitive work."""
from collections.abc import Mapping
import sys


def held_label(item, *, config=None):
    if config is None:
        from .config import Config
        config = Config()
    ident = item.get('id') if isinstance(item, Mapping) else getattr(item, 'id', None)
    if ident in config.haul_frozen_items:
        return 'frozen_items'
    labels = item.get('labels', ()) if isinstance(item, Mapping) else item.labels
    for label in labels or ():
        if label in config.haul_frozen_labels or label.startswith(config.haul_frozen_label_prefixes):
            return label
    return ''


def is_frozen(item, *, config=None):
    return bool(held_label(item, config=config))


def eligible(rows, *, root=None, log=None):
    from .config import Config, load
    cfg = load(root) if root is not None else Config()
    log = log or (lambda text: print(text, file=sys.stderr))
    out = []
    count = 0
    for row in rows:
        if is_frozen(row, config=cfg):
            count += 1
            ident = row.get("id", "?") if isinstance(row, Mapping) else row.id
            log(f"{ident} held: {held_label(row, config=cfg)}")
        else:
            out.append(row)
    if count:
        log(f"held items: {count}")
    return out
