# Freeze a fix binding after signed execution

`incident_fix_binding.freeze` joins the H2 executor receipt to the controller's
repository, scope and verification policy. It reads the private `executed-<key>`
receipt and requires the same seed ID, triage run and intent key. It never parses
the seed description or copies report `proposed_fix` text into authority.

The first binding wins under the existing atomic journal writer. Redelivery with
changed controller policy refuses with `fix-binding-conflict`; it cannot create a
second task for broader scope. A caller can mutate its returned dictionary without
changing the persisted binding. A missing, substituted or unsafe receipt cannot
establish a binding. Filesystem errors propagate for reconciliation.

This is a source adapter with no CLI, event subscription or runtime callback.
The controller must still persist the binding through the governed native board
path, supply the exact typed board reader to `incident_task.dispatch`, and obtain
literal current administrator approval. Freezing a binding grants no approval.
Ordinary job admission, durable launch claims and uncertain-reply reconciliation
remain in `incident_task`. Production board integration, event wiring and the
separately admitted real-alert acceptance remain open.

The focused composition test exercises a signed synthetic report through H2 seed
creation, frozen binding and one ordinary task admission, including redelivery.
Other controls reject policy changes and substituted execution receipts, and prove
that a frozen binding without approval cannot launch a task.
