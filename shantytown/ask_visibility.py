"""ASK-class items stay visible; only the operator records Brief's Later choice."""
from collections.abc import Mapping

# The operator-named spellings (`needs-<operator>`, `decision-<operator>`) come
# from configuration; see operator_labels.
ASK_LABELS = frozenset({'blocked:human', 'desk', 'decision-needed'})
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


def ask_labels(root=None):
    from .operator_labels import decision_labels, needs_labels
    return ASK_LABELS | needs_labels(root) | {
        label for label in decision_labels(root) if label.startswith('decision-')}


def is_ask(item):
    from .operator_labels import ask_title_prefixes
    value = _fields(item)
    labels = label_names(value.get('labels'))
    return (str(value.get("issue_type") or value.get("type") or "").strip().lower() == "ask"
            or bool(ask_labels() & labels)
            or value.get('blocker_kind') == 'blocked:human'
            or str(value.get('title', '')).strip().lower().startswith(ask_title_prefixes()))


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
