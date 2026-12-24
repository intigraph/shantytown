"""ASK-class items stay visible; only the operator records Brief's Later choice."""
from collections.abc import Mapping
from . import operator_policy


def ask_labels():
    """Labels that make an item an ASK, from the deployment's [operator]."""
    return operator_policy.current().ask_labels

REFUSAL = ('Operator ruling bsf8: ASK-class items must stay visible and cannot be deferred; '
           "use Brief's Later choice, recorded by the operator, not by an agent")


def _fields(item):
    return dict(item) if isinstance(item, Mapping) else vars(item).copy()


def label_names(labels):
    """Read supported label values; mapping keys are never label entries."""
    if isinstance(labels, str):
        labels = labels.split(',')
    if not isinstance(labels, (list, tuple, set, frozenset)):
        return frozenset()
    names = set()
    for label in labels:
        if isinstance(label, Mapping):
            label = label.get('name')
        if isinstance(label, str):
            names.add(label.strip())
    return frozenset(names)


def is_ask(item):
    value = _fields(item)
    labels = {operator_policy.normalize_label(v) for v in label_names(value.get('labels'))}
    return (str(value.get("issue_type") or value.get("type") or "").strip().lower() == "ask"
            or bool(ask_labels() & labels)
            or value.get('blocker_kind') == 'blocked:human'
            or str(value.get('title', '')).strip().lower().startswith(
                operator_policy.current().ask_title_prefixes))


def refuse_deferral(item, changes):
    """Check before any staging write, also covering a new human blocker."""
    prospective = _fields(item) | changes
    deferring = changes.get('status') == 'deferred' or bool(changes.get('defer_until'))
    # Classification changes must not strand a newly recognised ASK on an
    # already deferred item. Reopening in the same request remains safe.
    classifying_deferred = (prospective.get('status') == 'deferred'
                            and bool({'labels', 'title', 'blocker_kind', 'issue_type', 'type'} & changes.keys())
                            and (is_ask(prospective)
                                 or changes.get('blocker_kind') == 'blocked:human'))
    if not deferring and not classifying_deferred:
        return
    if (is_ask(item) or is_ask(prospective)
            or changes.get('blocker_kind') == 'blocked:human'):
        raise ValueError(REFUSAL)
