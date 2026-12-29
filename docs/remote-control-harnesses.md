# Remote control for standing agents

Use this runbook for an authorized **standing crew** session. Exclude ephemeral
jobs, including review jobs. A worker role alone does not identify a job.
Claude and Codex skip the deployment remote-control setting for bound jobs.
Do not add remote flags, pair a job, or expose its workspace through a server.

## Choose the launch policy

In the deployment's `shantytown.toml`, edit the existing environment table.
Use an explicit off setting when remote access is unwanted.

```toml
[env]
SHANTY_REMOTE_CONTROL = "false"
```

Check which changes your installed `st` contains. The AGY launcher
([#1844](https://github.com/intigraph/shantytown/pull/1844)) and remote list
([#1846](https://github.com/intigraph/shantytown/pull/1846)) are independent
proposals. Treat each as pending until verified in your build.

| Effective value | Claude Code | Codex | AGY before #1844 | AGY with #1844 | OpenCode |
| --- | --- | --- | --- | --- | --- |
| Unset | On | Off | Ignored | Off | Ignored |
| `"false"` | Off | Off | Ignored | Off | Ignored |
| `"true"` | On | On, subject to prerequisites | Ignored | On | Ignored |

The switch controls what `st` requests at launch. Review all affected
harnesses before opting in. A nonempty file value takes precedence over the
ambient environment. Check both sources if the file cannot be read or parsed.
An unrecognized nonempty boolean refuses the affected launch.

A change applies on the next normal launch. It neither converts a running
local session nor revokes an existing connection. Let active work finish.
For rollback, set the switch off, disconnect existing access through the
provider, and verify that the device loses access. Check provider preferences
separately for automatic connections.

## Check the harness

The versions below are snapshots from installed CLI help. They establish
command availability only. Account eligibility, organization policy, deployed
adapter version and device access need separate verification.

### Claude Code 2.1.358

For a new session, `st` adds `--remote-control <card-name>` when enabled.
For an authorized running interactive session, Claude supports
`/remote-control` (alias `/rc`). Check the connection indicator and find the
matching session in Claude on the web or mobile under the same account.
Keep the local session open. See [Claude Remote Control](https://code.claude.com/docs/en/remote-control).

### Codex 0.177.3

The experimental `remote-control` command manages an app-server daemon.
For a new enabled session, `st` uses a managed standalone payload and a
per-card Unix socket. A missing payload can produce a warning and a local
TUI. With the payload present, attachment requires successful
`remote-control start --json` reporting `connected` and `timedOut: false`.
If readiness expires, attachment fails. See [Codex launch prerequisites](harnesses.md#4-launch).

For an existing session, use these **operator checks on the owning host**
only when authorized. They contact local control sockets.

1. Inspect `st agent remote list --json`. Match the card and host. Check
   `availability` separately from `remote_configured` and `managed_payload`.
   Only local Codex cards get a live status query. Other hosts and harnesses
   can appear as `unavailable`. Treat `inactive`, `unknown`, or any state
   other than `connected` as insufficient to pair.
2. Use `st agent remote pair --dry-run <agent>` to check the selected card
   without issuing a code. Neither check starts or enables a daemon.
   For a local-only TUI, plan a normal enabled launch.
3. Only for a confirmed target and approved device, use
   `st agent remote pair <agent>` in a private terminal. It requires a
   connected daemon and checks environment identity. Enter the temporary
   code directly in the intended client. On timeout, reconcile device state
   before any retry. Verify the thread in [ChatGPT mobile](https://developers.openai.com/blog/mastering-codex-remote-for-engineering).

### Antigravity CLI (agy) 1.6.4

Native interactive Remote Control supports `--remote-control` at startup and
`/remote-control` in a running session. Check the matching instance in the
Antigravity dashboard. Use `/remote-control off` to disconnect it.
The separate `agy remote-control` daemon has its own lifecycle and Business
pairing commands. Neither `--remote-agent` nor the local `--hub` UI is the
interactive connection. See [Antigravity Remote Control](https://antigravity.google/docs/remote-control/).

Before #1844, the adapter supplies `--sandbox --settings` without requesting
Remote Control. With #1844, an enabled interactive standing session adds
one `--remote-control` on a new or resumed launch. Bound jobs skip the
setting even if malformed. Headless requests stay local. The switch does
not start the separate daemon. Codex pairing does not apply to AGY.

### OpenCode 1.18.35

Installed help advertises a client/server workflow. No equivalent named
`--remote-control` flag or `remote-control` subcommand appeared in top-level
help. The [OpenCode web guide](https://opencode.ai/docs/cli/web/) describes
server access. Client syntax and authentication defaults can vary by release.

- `serve` starts a headless server. `web` starts a server and opens a browser.
  Both advertise a default bind address of `127.0.0.1`.
- `attach <url>` connects to an existing server. Its `--session` option selects
  a session to continue. This does not establish that an arbitrary running
  TUI is reachable. The `st` adapter launches the TUI with `OPENCODE_CONFIG`
  and supplies no server or attach command. Remote MCP entries configure
  tools only.
- Keep listeners on loopback. Avoid wildcard binds, LAN exposure, extra
  CORS origins and `--mdns`, which can change the default bind to all
  interfaces. Another device's loopback points to itself. Without verified
  server authentication and an approved private transport, stay local.
  Do not start another server to discover a running card.

## Compare settings with the running session

Before #1846, local Claude, AGY and OpenCode rows in
`st agent remote list --json` report `availability: unavailable` without
launch evidence. Missing fields say nothing about the running session.
With #1846, the list skips jobs, leaves foreign cards unprobed and reports
local OpenCode as `unsupported`. Only Codex has a live connection check.

For local Claude and AGY with #1846, check these independently on an
authorized inventory. Both retain `availability: unavailable` and
`connection: unknown` even when the flag is present.

1. **Effective setting.** Compare `remote_configured` with the table's
   Claude or **with #1844** AGY column. The list uses AGY's opt-in policy
   even if the installed launcher predates #1844. An invalid value gives
   `null`. A true value alone cannot confirm a launch.
2. **Observed launch.** On Linux, `launch_flag` checks the selected pane's
   matching process arguments for `--remote-control` (also `--rc` for Claude).
   Text inside a prompt or after `--` does not count. Expect `false` for
   an inspected command without the option and `null` for unavailable
   evidence, including an unreadable command line or a different executable.
3. **Disagreement.** After enabling the setting, an older local session can
   show `true` for configuration and `false` for the flag. After disabling,
   a session launched with the flag can show the reverse. Neither result
   establishes whether access is active. Check the device separately.

## Verify from the device

Match the trusted account, host, workspace and current conversation against
the local terminal. A display name may be duplicated. Local labels do not
rename phone entries. Stop on ambiguity. Observe a fresh, harmless update
in the same thread on both surfaces before claiming device access.
A connected relay alone leaves device access unverified. Never approve a tool
request as a test. Keep credentials, pairing codes, QR images, links and raw
pairing output out of configuration, logs and tickets.

## Repeat the offline checks

Run only version and help queries for this inventory. No daemon, session,
device pairing or live registry query is required.

```sh
for cli in claude codex agy opencode; do
    "$cli" --version
    "$cli" --help
done
codex remote-control --help
agy remote-control --help
opencode serve --help
opencode web --help
opencode attach --help
st agent remote list --help
st agent remote pair --help
```

Compare the output with `shantytown/deployment.py` (`deployment_default`),
`shantytown/harness.py` (Claude and Codex launch and job binding),
the launch methods in `shantytown/agy.py` and `shantytown/opencode.py`,
and the status and pairing paths in `shantytown/agent_remote.py`.

For offline regression checks, use the tests in the corresponding revision.
In #1844, `tests/test_agy_remote_control.py` compares composed commands with
the setting unset and enabled, checks file overrides and rejects malformed
crew settings. In #1846, `tests/test_remote_discovery.py` uses fixtures to
check both mismatches above, missing observations and argument boundaries.
Neither suite verifies a device.
