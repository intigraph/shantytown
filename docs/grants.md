# Observe-only job grants

Grants are unsigned observations, not warrants that authorize execution. Nothing
is refused because of a grant. Existing authorization checks still apply.
Signing, Biscuit verification and enforcement are outside this version.

Put TOML templates in `$SHANTY_ROOT/grants/*.toml` and an explicit Camayoc command
catalog snapshot in `grants/commands.json`. The files in `examples/grants/` show
the format; they are examples, not an installed catalog. A missing catalog is
reported as UNKNOWN. No files are installed into the live root automatically.

Resolution uses an administrator's `grant:<template>` seed label first, then the
first matching template in filename order, then the parent's resolved grant,
then the read-only default. Matches can constrain labels, type or parent.
Heuristics are recorded as not used; supplied heuristic knowledge cannot add
commands. Binds accept constants or dotted `seed.*` and `pendant.*` paths.
Missing binds remove the command from the observation; multiple candidates
remove it and append a nonblocking Ask comment. Outward and spend commands need
a bind. Removal is descriptive and does not remove execution permission.

```console
st work grant show ITEM
st work grant assign ITEM lifegraph --add memory.query --remove memory.record --dry-run
st work grant clear ITEM --dry-run
st work grant stats --since 2026-11-29T00:00:00+00:00
```

Assign and clear require the caller's administrator role. They store a label
and a parseable `st-grant-assignment/v0` comment with add/remove lists and actor.
Writes are verified; an uncertain result must be inspected before retrying.

Every spawned job records its resolution and gets a single `Grant (observe)`
briefing line. Resolver errors fall back to rule 5 and appear in that line.
The private 0600 `ephemeral/<job>/grant.json` file is passed through
`CAMAYOC_GRANT` to both harnesses. A dry-run previews without writing a grant or
Ask. A grant-file failure is recorded and does not block spawning.

The `st-grant/v0` JSON fields are `schema`, `mode`, `signed`, `item`, `job`,
`principal`, `resolved_at`, `expires`, `rule`, `rule_name`, `template`,
`assigned_by`, `commands`, `removed`, `knowledge`, `digest`, plus observation
metadata `asks`, `heuristic`, `catalog` and optional `error`. Each command has
`name`, `bound`, `limits` and `reach`. Removed entries have `name` and `reason`.
The digest is SHA256 of sorted, compact JSON with `digest` omitted. It detects
changes but authenticates nobody. `mode` is always `observe`, `signed` is false.

Camayoc appends verdicts to `<grant path>.observe.jsonl`. Stats show rule shares,
default rate, bound share for write and above, granted commands never called,
and would-refuse counts by reason and command. Missing logs mean not-run; empty
logs and actual results are distinct. Malformed logs mean unknown. The
50-closed-seed replay is deferred; `replay` explicitly reports not-run.
