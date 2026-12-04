# Provider-neutral configuration migration

Use neutral deployment keys for forge access and secret resolution. Deprecated
spellings remain read aliases for one release and emit a deprecation warning.
When both spellings are present, the neutral key wins. Remove the old spelling
after upgrading; the compatibility window is one release, not a permanent API.

| Deprecated spelling | Replacement |
|---|---|
| `SHANTY_FORGEJO_URL` | `SHANTY_FORGE_URL` |
| `SHANTY_FORGEJO_HOST_ALIASES` | `SHANTY_FORGE_HOST_ALIASES` |
| `SHANTY_FORGEJO_TOKEN` | `SHANTY_FORGE_TOKEN` |
| `SHANTY_FORGEJO_TOKEN_FILE` | `SHANTY_FORGE_TOKEN_FILE` |
| `SHANTY_FORGEJO_AUTH_ERROR` | `SHANTY_FORGE_AUTH_ERROR` |
| `ephemeral.forgejo_token_ref` | `ephemeral.forge_token_ref` |
| `infisical:KEY` | `secret:KEY` |

Configure `[env] SHANTY_SECRET_COMMAND` to invoke your secret manager's CLI with
`{reference}` as one argument. Both secret schemes use this command during the
alias window. The launcher no longer reads `~/.infisical/credentials`; move any
Infisical login and retrieval into the configured command. Crew server entries
should declare `credential_ref = "secret:EXAMPLE_TOKEN"` or a `file:` reference
and retain their `token_sha256` pin. Entries without `credential_ref` use their
existing key for one release and warn. Configure `[launch] forbidden_env_prefixes`
for deployment-specific environment filtering.

## Adapter identifiers

The Forgejo adapter keeps its implementation identifiers: the tracker backend
selector and forge event selector are `forgejo`, native landing uses
`--forge forgejo`, and its workflow directory is `.forgejo/`. These identifiers
are adapter internals, not deployment configuration key aliases. The Python
adapter modules keep their existing import names. GitHub event selectors remain
`github`. Replace `<forge-backend>` and `<forge-adapter>` in generic examples
with the installed adapter's selector.
