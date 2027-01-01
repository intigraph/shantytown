# Worker hook contracts and receipts

Use this page to distinguish a hook that st configured from an event the
provider delivered and an action the controller accepted. The offline cases in
`tests/test_harness_hook_parity.py` render fresh worker settings, parse synthetic
transcripts and exercise the AGY bridge with a fake command runner. They use
a fixture Bash guard and no deployment bundles. They establish adapter behavior
only. For launch options and historical provider probes, see [Harnesses](harnesses.md).

## What reaches the worker

Claude Code combines role or agent JSON with workspace settings. Codex uses
the selected home’s `config.toml` after workspace provisioning. Reading only
the Codex role template misses capture hooks. AGY uses a separate native
`launch-settings.json` for options. Its workspace `.agents/hooks.json` group
calls `shantytown.agy_hooks` with the canonical worker JSON. Only the five
events in that projection can reach the bridge.

| Boundary | Claude Code | Codex | AGY interactive |
| --- | --- | --- | --- |
| Startup | `SessionStart` includes the resume brief and session anchor | Same event and builders | `SessionStart` writes a receipt before command execution. Context returns through `injectSteps`. |
| User prompt | `UserPromptSubmit` runs incident recall | Same event with Codex recall | `PreInvocation` maps to `UserPromptSubmit` only at `invocationNum == 0`. It takes `lastUserInput` and inherits the Claude recall command. |
| Before a tool | `PreToolUse` matches Bash, edits and configured MCP guards | Bash, `^apply_patch$` via `codex_pre_edit` and configured `mcp__.*` guard ([#1836](https://github.com/intigraph/shantytown/pull/1836)). | Catch-all `PreToolUse` translates native names and arguments before applying canonical matchers. |
| Result | Capture on `PostToolUse` and `PostToolUseFailure` | Both capture events added during provisioning | Only `PostToolUse`. Native `error` becomes `tool_response.error`. No distinct failure event reaches the bridge. |
| Stop | Worker sends before haul. Blocking drain supported for receiving roles. | Same routing. A block needs a nonempty reason. | Worker only. A block can produce `continue` with a reason once per turn, only for `fullyIdle: true` and `terminationReason: NO_TOOL_CALL`. |
| Recovery | Workspace `PreCompact` checkpoint and async `StopFailure` notification | Pre-cycle gate, no equivalent default events | Neither event is projected. No qualified automatic clear or blocking drain. |
| Job report | Explicit report to the controller | Same controller | Same ledger semantics after admission. Headless review uses a separate wrapper. |

AGY inherits Claude’s capture commands. Exactly one capture per result and
Stop depends on [#1835](https://github.com/intigraph/shantytown/pull/1835).
Its `tests/test_provider_capture.py` checks the actual invocation count.
Older builders can register the same command twice for those events.
The outcome recorder pairs on session, agent and `tool_use_id` or
`tool_call_id`. AGY forwards a consistent native `id`, `callId` or
`toolCallId` as `tool_use_id` and rejects conflicts. The fixture without an ID
still cannot produce a paired outcome. The [opt-in completion provider](harnesses.md#antigravity-cli-agy-experimental)
requires an ID and a storage receipt. Codex shell hooks can use an inner execution
ID and lose exit status. Keep native transcript IDs separate and leave missing
process status unknown. Never join on command text or timing.
The canonical `PostToolUseFailure` and `StopFailure` entries have no native route.

### Workspace trust failure in AGY 1.6.4

The reported launch stopped at workspace trust with the accepting row **above**
the selected exit row. The fixture preserves that order and selection.

```text
  Yes, I trust this folder
❯ No, exit
```

The fixture omits the workspace path. The AGY picker refuses an unverified
workspace before navigating. The older shared picker can move down but never
sees the accepting row selected on this unchanged screen. Both refuse
confirmation and send no Enter. Enter on the selected row would exit.
The fixture makes no assumption about cursor wrapping
or a successful key sequence. No session start, prompt delivery, tool execution
or report follows from seeing this dialog. Earlier AGY 1.4.12 bridge evidence
does not qualify 1.6.4 startup. Record the blocked state and require a separate
authorized observation of startup and the native receipt before claiming success.

## Stop feedback alongside session capture

Keep the deployment's `SHANTY_STOP_CAPTURE` command independent of a feedback
bundle. Register feedback as its own `Stop` command. Both can ask for work with
`{"decision":"block","reason":"…"}`. Give each a nonempty reason and guard
each request independently with `stop_hook_active` and a durable marker if
it should run only once per session. A denied tool need not produce a result.
Neither command should depend on seeing a subsequent `PostToolUse`.

| Adapter | Handling of two requests |
| --- | --- |
| Claude Code and Codex | st emits both commands. The native harness controls scheduling and delivery. Avoid ordering dependencies. On a host that stops at the first block, use one blocking requester and a passive observer only if observer delivery is assured. |
| AGY | The bridge joins both reasons in one eligible continuation. Replayed Stops still run observers with the active flag set. A new user turn resets the guard. |
| OpenCode | After a chat message, session idle dispatches Stop. With a known model the bridge sends one prompt with both reasons. Nested idle during that prompt runs observers with the active flag set. Later idle events can request again once the prompt returns. |

Within one rendered settings file, matching Stop declarations with the same
matcher and equivalent command share one entry. The built-in entry wins,
then the first registered entry in registry traversal order. Each delivered
Stop can invoke capture again. Invocation and a new capture request are
separate events.

`st ops hooks check` reports a missing registered command or an unsupported
event. Without a delivered Stop there is no feedback or capture through that
event. `tests/test_stop_composition.py` checks rendered settings, simulates
native responses and exercises both bridges with synthetic commands. It
cannot certify live delivery or tool permissions.

## Evidence needed for a live claim

1. **Startup.** Record provider version, workspace, session, running process
   and selected artifacts. For Claude and Codex require a native event and
   matching hook output for that launch. A settings pointer alone shows
   configuration. For AGY verify the receipt pointer, conversation ID,
   workspace, PID and process start identity, and current hashes of canonical
   settings, native settings and workspace hooks. A stale receipt leaves
   readiness unknown. Even a valid receipt precedes the individual commands.
2. **Prompt and recovery.** Require a unique exact input in the expected
   session after dispatch. Claude’s `native_proof` accepts a top-level user
   message with UUID or a matched enqueue, absorbed removal and human command
   attachment. Codex requires a unique started turn and a completed
   `UserMessage` on that thread and turn. Reject duplicates, stale records and
   quotes. AGY injection and startup receipts prove no equivalent consumption.
   Before replaying an uncertain delivery, reconcile native evidence. For a
   resume claim, also match the checkpoint or handoff to the new session’s
   resume output.
3. **Allow, deny and result.** Correlate session, tool identity, call ID,
   guard decision and native execution records. For Claude and Codex a silent
   guard permits normal permission handling. Require a blocked event and no
   execution for denial, and an execution plus matching success or failure for
   allowance. AGY maps `run_command.CommandLine` to `Bash` input `command`.
   Successful guard completion without a refusal returns `allow`. A nonzero
   exit, block or permission denial returns `deny`. Unknown pre-tool identities
   fail closed at the adapter. Check native enforcement separately, including
   whether errors actually reach the post hook.
4. **Stop.** Compare `stop_hook_active` on the initial Stop and the Stop
   after a hook-requested continuation. Claude Code and Codex report `false`
   then `true`. The AGY bridge tracks the continuation per conversation and
   supplies the same sequence. The offline test requests a block both times.
   The first eligible Stop returns `continue` with the reason and the second
   returns `{}`, preventing another continuation in that turn.
   For native verification, require the termination reason, hook decision and observed
   next turn carrying the reason for a continuation claim. An error, cancellation
   or busy AGY stop cannot qualify a normal idle drain. Verify persisted send
   and recipient delivery separately.
5. **Reporting.** A Stop can increment the job turn count while the result is
   empty. Require controller acceptance and a matching persisted result with
   cause `report`, verdict and summary for the same job. The first result wins
   even if a timeout races the report. Reconcile an uncertain acknowledgement
   before any retry. The AGY headless review wrapper also checks the unchanged
   review binding and the reviewed head for a non-blocked verdict. Provider
   success output alone cannot establish acceptance. See
   `tests/test_agy_headless.py` for refusal and moved-target cases.
