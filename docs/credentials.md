# Credential delivery

Operators declare credential references in `shantytown.toml`. The launcher
resolves them at each launch, using the controller's authority, before dropping to the recipient identity. It does
not interpret services, authenticate accounts, mint tokens, or guess file paths.

```toml
[[credentials]]
name = "EXAMPLE_API_TOKEN_FILE"
source = "file:/operator/private/example-token"
deliver = "file"
to = ["crew", "jobs"]
```

`name` is the recipient environment variable. Runtime identity and home variables
(such as `HOME`, `SHANTY_AGENT`, and `SEEDS_ACTOR`) are reserved. `source` accepts an absolute
`file:` path, `env:VARIABLE`, or `command:executable argument ...`. Commands use
argv parsing without a shell and a 15-second timeout; their diagnostics are
suppressed on failure. Sources must be nonempty, at most 1 MiB, and contain no
NUL. File sources must be regular files without symlinks at the final component.
Source permissions and command authorization remain the operator's responsibility.

`deliver = "env"` sets the value directly. `deliver = "file"` writes a new 0600
file under the recipient's private `.shantytown-credentials` directory and sets
the variable to its path. A file delivery preserves the payload bytes as UTF-8,
including trailing newlines. Delivered files remain available for the session;
operators remove them after retiring that identity or session. No payload is
written into launch commands, cards, job records, or configuration. Codex shell
snapshots are disabled for launches receiving declared credentials.

`to` selects `crew`, `jobs`, or both. Failed declared delivery refuses the
launch with a generic diagnostic. Existing sessions are not updated; use the
normal lifecycle to launch a new session after changing declarations.

Adapters independently define their environment interfaces. For example, the
Forgejo PR adapter accepts `SHANTY_FORGE_TOKEN` or `SHANTY_FORGE_TOKEN_FILE`.
Declare the appropriate name above. With neither set, it refuses and names
these variables. It never discovers credentials in a user's home directory.
The older `[ephemeral].forge_token_ref` remains compatible for existing jobs;
new generic declarations take precedence for the same destination name.
