"""Shared lifecycle vocabulary for work item and owner reads."""

REVIEW_WAITS = ("in_review", "awaiting_acceptance")
PLATE_STATUSES = ("hooked", "in_progress", "open")
OWNER_STATUSES = (*PLATE_STATUSES, "blocked", *REVIEW_WAITS)
NONTERMINAL = (*OWNER_STATUSES, "deferred")
ITEM_STATUSES = (*NONTERMINAL, "closed")
KNOWN_STATUSES = (*ITEM_STATUSES, "tombstone")
