# Harness qualification checklist

Use one copy of this checklist per CLI version, model, role and launch mode.
A standing worker, a resumed session, an isolated task and a headless review
can load different settings and credentials. Qualify each separately. Keep
AGY and OpenCode worker-only until a native **blocking** Stop can hold a
receiving role through delivery. Neither adapter establishes that capability.

## What the evidence covers

Record the following stages separately in the work record, with the date,
platform, version, test or observation, expected and actual results, and a
private evidence pointer. Keep credentials, prompts and raw traces out of PRs.

| Stage | Evidence needed |
| --- | --- |
| PR-only or branch-only | Proposed change and exact tests run against it. Do not count it in the installed feature set. |
| Merged source | Change present on the target branch. A passing fixture qualifies only the tested input and code path. |
| Installed | Read back the serving build, resolved executable and version, effective configuration and selected plugins on the target. Check for an older running process. |
| Verified | On that installation, observe the intended effect and a negative control in the same mode. Record the actual session, tool and controller receipts privately. Missing, stale or ambiguous evidence stays UNKNOWN. |

The inventory below describes source as of 2026-12-30. The earlier AGY
[worker adapter](https://github.com/intigraph/shantytown/pull/481) merged.
Installed CLI discovery and earlier 1.4.12 hook observations did not qualify
the 1.6.4 trust dialog. OpenCode 1.18.35 has measured tool interception and
composer behavior. Neither observation proves a current end-to-end rollout.
The [memory proposal](https://github.com/intigraph/shantytown/pull/1837)
and separate AGY isolation experiments are outside this source baseline.
Treat parser recognition of `--disable-memory` and the embedded service option
`--no-server` as inputs to a test, never proof of memory isolation.

## Compare the adapters

Read each row across before reusing a capability. PR numbers identify changes
in [Shantytown](https://github.com/intigraph/shantytown/pulls) unless named
otherwise. The last column gives the next proof needed for OpenCode.

| Boundary | Claude Code and Codex | AGY changes and limits | OpenCode today and remaining proof |
| --- | --- | --- | --- |
| Install and launch | Claude selects JSON with `--settings`. Codex selects a private `CODEX_HOME` and TOML. | Separate canonical JSON, native launch settings and workspace hook and MCP files. The launch flag alone loads no hooks. | #160 and #169 select `OPENCODE_CONFIG` and refresh a private JS bridge. Prove the selected plugin actually ran in the intended directory, including after an override or resume. |
| Identity and readiness | Both have pane readers and native prompt evidence. Codex waits for an empty composer. | #1832 checks the elected workspace and rechecks selection before Enter. Require separate readiness and a process-bound SessionStart receipt. | #826 gives startup 30 seconds. A matching footer proves neither process identity nor bridge freshness. Bind native session, process start and effective config to the card. |
| Hooks and policy | Claude matches native edits. Codex adapts patches. Both can run shell and configured MCP guards (#1836). | #1833 compares events. #1834 maps native reads and propagates denials. #1839 limits idle continuation to once per turn. | `opencode_bridge.py` maps creation, prompt, tool before/after and idle. Ambiguous MCP names and unmeasured `apply_patch` are refused. Verify patch targets, failure events and blocking drain before expanding support. |
| Credentials and limits | Check Claude's selected account and Codex home independently, including the job environment. | No named profiles or paid fallback. #1513 rejects expired usage. #1814 rejects missing advisory credentials and invalid results. | Private config supports static headers. Named credentials and dynamic helpers are refused. Native usage is unknown. Prove provider-specific limits and local model resource release separately. |
| MCP and attribution | Inspect the workspace kit and the provisioned Codex home against the approved manifest. | Workspace projection and #1840's restricted headless reads have different authority. | #797 checks job profiles and rejects ambient MCP. Hook children set five Quipu identity fields. Verify actual server attribution and tenant isolation independently. |
| Feedback and history | Both capture tool outcomes and Stop. Claude has a pre-compaction checkpoint, Codex a pre-cycle gate. | #1835 removes duplicate capture. #1841 and #1853 route identified completions and deduplicate stats. #1838 retains a verified single-session export. | The bridge can return context on a later turn. Offline hooks preserve native call IDs and dispatch only the first completion per session and call within one bridge instance. Isolated jobs also suppress replays across relaunches using an empty marker keyed by a hash in private job state. A lost reply does not trigger another dispatch. A crash after claiming can lose delivery. Unidentified callbacks remain independent. Verify native failure delivery, feedback consumption, private export and recovery after teardown. |
| Native memory | #1842 removes automatic Claude index import from Codex. Claude lifecycle code can still enable memory. | No verified memory-off guarantee in this baseline. | No proven native memory convention. Test provider storage and any shared server separately from project instructions. |
| Remote control | Claude uses a named session and Codex a managed payload and per-card socket. | #1844 adds the standing-session flag. #1846 separates configuration from observed launch. | Local only. A request is refused. Require authenticated same-session attachment, loopback binding and protected transport before enabling it. |
| Task delivery and review | Both support blocking Stop and the controller report path. | #793 scopes tools. #1831 refuses read-only tasks. #1815 binds offline review to a job and receipt. | #835 and #836 recognize a filling composer. #847 shortens the prompt and #860 defaults tasks to no MCP. Prove intact instructions, exact consumption and independent review acceptance before widening jobs. |

## Acceptance checklist

Run the offline checks below first. The observations in this list require a
separately authorized test installation. Leave unchecked rows open.

- [ ] **Install and identify.** Confirm the binary, minimum supported version,
  card, model, role, workspace, skills and emitted role or agent override.
  Compare the live process and start time with the selected artifacts. For AGY
  change a fixture hook after SessionStart and require the receipt to go stale.
  For OpenCode verify both working directory and `PWD`. Refuse a missing bridge
  or mismatched workspace. Never accept provider terms automatically.
- [ ] **Check the terminal.** Resolve `[tmux] socket`, then
  `SHANTY_TMUX_SOCKET`, then the default. Verify the same pane on that server
  from outside the launching shell. Record actual columns and rows. Detached
  jobs normally use at least 160×88 unless `SHANTY_JOB_TMUX_SIZE` overrides it.
  Replay a narrow, wrapped prompt and a slow paste. Withhold keys on clipped,
  busy, changed or ambiguous frames. Never use a generic Enter to clear a
  trust or feedback dialog.
- [ ] **Prove delivery and feedback.** Follow one unique message from durable
  inbox through observed submission to a native user turn. A matching echo
  alone cannot acknowledge it. Reconcile an uncertain send before retrying.
  Check that a guard reason or context hint reaches the intended next turn
  once. Verify Stop send, recipient drain and persisted acknowledgement
  independently. Exercise cancellation and a second idle callback.
- [ ] **Constrain tools.** Compare the job allowlist with effective servers,
  skills and hooks. Require a nonempty known Quipu stored-query result, a
  matching tracker read, a Bobbin search and a Yupana symbol lookup. Verify
  harness, agent, host, session and model at the receiver. Test both discovery
  orders (Yupana #325). An optional discovery error can precede successful
  initialization. A tenant label or tool listing cannot prove access control.
  Use distinct fixture roots, deny cross-root reads and writes, and check
  Yupana's edit decision against an allowed file and an unchanged denied file.
  Include shell, move destination, MCP and missing-guard cases.
- [ ] **Trace outcomes.** Pair one success and one failure by session and
  call ID. Verify one local count each and a matching stored receipt for each
  configured Desire Path delivery (Desire Path #129 and #131). Lose a receipt
  and redeliver in a fixture. Check for duplicate writes and stale IDs.
  AGY's provider is opt-in. Local counts alone cannot confirm ingestion.
- [ ] **Separate history from recall.** Verify memory settings after all
  overrides for fresh, resumed and job launches. Use paired synthetic sessions
  with a unique canary and a positive detection control. Require no generated
  memory or recall in the independent session, including through a shared
  service. Preserve explicit instructions, Quipu access and authorized resume.
  Verify private export, revision and integrity after teardown. Reject a
  tampered snapshot. The AGY retention helper needs an export from a trusted
  producer and does not establish automatic collection.
- [ ] **Isolate accounts and quota.** Check the exact model group, reset
  time and fresh usage against the admission decision for both tasks and
  reviews. Test missing, expired and malformed readings with a healthy
  unrelated provider. Require a freeze on lost signal where configured.
  Never substitute another provider's allowance or infer refill from time.
  Check that secrets stay out of arguments, logs and sibling jobs.
- [ ] **Check remote posture.** Compare requested, observed and device-side
  state for the same standing session using the [remote runbook](remote-control-harnesses.md).
  Verify disabled and malformed settings and local-only jobs. A launch flag
  alone cannot prove attachment.
- [ ] **Qualify each job path.** Bind the effective profile, worktree and
  report to one job. Require a normal item-to-PR run with drained Stop and one
  accepted result. Test timeout, duplicate report and moved review head.
  AGY's attended advisory uses a temporary token copy, denies all tools and
  requires separate posting against the unchanged open head. Its offline
  headless adapter uses a credential-free home and requires successful approved
  reads. Test denial despite a successful outer result. Neither grants native
  approval, unattended review or review-fix authority.
- [ ] **Activate and roll back.** Save the prior card, routing, caps and
  settings references. After approval, limit activation to one isolated
  canary per permitted mode. Verify installed task and review receipts and
  governor response before expanding the pool. On drift, leakage, duplicate
  effects or unknown required evidence, stop new admissions, drain in-flight
  work, restore the prior reviewed configuration and build through normal
  deployment, then verify the previous route and retained history.

## Offline proof commands

From a checkout with test dependencies, run these groups independently.
Inspect skipped tests for missing facilities. A skipped control leaves its
claim open. For another adapter, add its fixtures to each applicable group.

```sh
python3 -m pytest -q tests/test_harness_config.py tests/test_socket_and_root.py \
  tests/test_tmux_job_size.py tests/test_agy_trust.py tests/test_opencode_harness.py
python3 -m pytest -q tests/test_harness_hook_parity.py tests/test_worker_policy_hooks.py \
  tests/test_agy_hooks.py tests/test_agy_stop.py tests/test_provider_capture.py
python3 -m pytest -q tests/test_opencode_completions.py tests/test_agy_completions.py tests/test_agy_stats.py \
  tests/test_history_agy.py tests/test_crew_memory.py tests/test_agent_remote.py
python3 -m pytest -q tests/test_ephemeral_delivery.py tests/test_idle_work.py \
  tests/test_job_tool_profiles.py tests/test_agy_usage.py tests/test_agy_job.py \
  tests/test_agy_headless.py
```

See [Harnesses](harnesses.md) for configuration and the two review paths,
[hook contracts](hook-parity.md) for receipt semantics and
[local models](local-models.md) for OpenCode's native controls.
