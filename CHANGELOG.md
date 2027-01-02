# Changelog

## Unreleased

### Features

* A queued job follows the current priority of its item, up and down, and keeps its age: P0 starts before P1, whoever queued it. The number was written once, when the job was queued, so P0 items waited for hours as P2. Waiting jobs follow priority changes on the next tend listing or the next read of only the waiting items before a drain fills a free slot, at most once a minute; a full pool reads nothing. A failed read keeps the last number and `--list` says it is old. `--priority` below the item is refused, and above it needs a lead and `--priority-reason TEXT`. A task whose item is blocked, held, parked or deferred is passed over, and `--list` says why.
* `[ephemeral] priority_slots = N` keeps the last N slots of the pool for P0 jobs, inside `max_agents`, so a P0 that somebody waits for no longer waits for an ordinary job to end. `st agent spawn --pool priority-slots N` changes it at run time. `--list`, `--pool status` and the exporter show the reserved and free slots, the longest wait of a P0 and the raises to P0 of the last 24 hours, and `--list` shows who raised each job. Off by default; no running job is stopped for it.
* `[hostio] pressure_pct` and `clear_pct` hold new work while tasks wait for the disk (`/proc/pressure/io`), beside the `[hostcpu]` limit and by the same rule. Either limit alone holds, and the refusal and `st agent spawn --pool status` name which one, with its reading and limit. Off unless set; running jobs are never stopped.
* `[ephemeral] forge_review_token_ref` lets the controller post a review job's Forgejo verdict comment with its own credential, after the job reports. The job token then needs no issue write, which on Forgejo also allows label edits. Unset by default, which keeps the job posting the comment itself. The comment is posted before any landing step; a verdict that could not be posted first lands nothing, and an unposted REQUEST CHANGES says its veto is UNKNOWN.
* The controller posts a Forgejo verdict comment only to the repository, pull request and head the review was launched on, read from a file the launch writes and not from the job's own record. Any other target, or no bound target, is marked `refused` and never posted. A malformed entry is marked once and no longer stops the comments after it.
* `[ephemeral.apply] attended = true` lets `--job apply` run under the ordinary job account instead of a separate protected UID. It is off by default. The exact green main commit, one group with explicit tags, rehearsal before apply, one apply per group and probes before and after stay required, and `refuse_groups` and `refuse_tags` name what an apply job, attended or protected, may never take. An attended apply that is interrupted, fails or has no known outcome keeps its group closed to new apply jobs until a lead or the administrator runs `st agent spawn --clear-apply NAME --reason TEXT`. When the pool is full an attended apply is queued like a protected one, and its checks, the refuse lists and the group's holds are read again when it starts.
* `st agent spawn --release-slot NAME --proof SHA256 --reason TEXT` lets the administrator free the slot of an ended job whose terminal evidence did not verify. The evidence, result and receipt are kept, and the audit is written with the release (aegis-xki.6).
* `[session_budget.context_by_harness.<harness>] context_window` declares context capacity per harness. Every agent whose card resolves to that harness uses it, including agents named at launch. Agent and role declarations still win, and the fleet window applies only when neither does. An explicit fleet window sized for one harness no longer under-reads another harness's smaller window, about 4x for a 1M fleet window over a 258k Codex window.
* An ephemeral job no longer logs in on another host. Harness rules deny `ssh`, `scp`, `sftp` and the MCP tool `batch_exec`, and an `ssh` gate first in the job's `PATH` passes only git's own transport, also for scripts, ansible and rsync. `[ephemeral.ssh_gates]` names read gates a job may reach with `ssh-gate NAME 'COMMAND'`. Apply jobs keep ssh for their dispatcher, and `--allow-root` drops the denies.
* `[ephemeral.spawn_roles]` names the crew roles that may queue ephemeral jobs: `jobs` for task, review and triage, `apply` for apply jobs. The default is unchanged (the administrator and leads). The result goes to the agent that queued the job, and no limit is raised. A role admitted only by the setting may pass no `--despite-*` override, `--after-report`, `--max-context-k` or memory cap, and may not put a job above the priority of its item.
* An apply job now waits in the queue when the pool is full. Its whole admission runs again when it starts, so an apply whose main has moved on is refused then.
* Check the live dependency and last activity before queuing a Chaski stale-blocker task.

* `st agent spawn --drain-events` accepts Chaski `ready-work` events (one per ready item revision in a focus epic), re-checks the live ready set and the pool's pick rules, and queues one pool task ticket that carries the event id (aegis-fh6.1.2).
* The ephemeral pool recruits from ranked ready work by default: `[ephemeral] recruit` now defaults to `true`, and `recruit = false` switches the pool off (aegis-dj67).
* Recruit the hosted `st:review` AgentType from a pinned WorkflowRun with focus-derived PR binding, persistent per-step idempotency and unsigned causal provenance. Package AgentType projection with an explicit governed adapter and read-back (aegis-za4f.22.3).

### Bug Fixes

* An agent's `[session_budget.context_by_agent]` table that sets only thresholds no longer hides the `context_window` its role declares. Capacity resolves on its own: agent, then role, then harness, then fleet. Thresholds are unchanged.
* Acknowledging a message that `st inbox` listed from a message window is one `sd msg ack` instead of `sd msg show` plus `sd msg read`. An ID without a known window, or an `sd` without that verb, keeps the two calls. A lost answer stays UNKNOWN and reads nothing wider.
* A job with a free slot is in it sooner. `st agent spawn` parsed every job record again for each of more than ten checks, much of it under the lock that other starts wait for, and read the fleet census one pane at a time after the forge. It now parses a record again only when its file changed, reads peers alongside local panes after forge checks when checking item holders, and reads the repository row once. Every check still runs before the agent does, on a ledger as fresh as before.
* The transcript scrub at a turn end no longer reads sessions that did not change, and appends new records to the derivative instead of writing it again. A refused relocation was cleaned in full and parsed again at every stop; it is now refused before its transcript is read, and its residual count is kept until the file or the policy changes. A stop that overlaps an active archive worker makes that worker run once more, so the records of the last stop are not left out. Only one scrub runs at a time on a host. The capture of raw text never waits for it, and a scrub that waits more than 30 minutes (`ST_HISTORY_SCRUB_WAIT`) is logged as failed and tried again at the next stop. A derivative is on the disk before the record that calls it current.
* The transcript scrub cleans only the records added since its last run, with output byte-identical to a full scrub. It falls back to a full scrub when the transcript was rewritten or shortened, or the policy changed. A refused relocation names its cause and no longer stops the other sessions; `st-history-scrub.sh --repair-relocations` corrects public modes. The archive worker runs at lower CPU priority.
* The retained-workspace refresh reads git without optional locks. Its budget kills git mid-status, which had left zero-byte `index.lock` files that refused later writes in those trees (aegis-xk2).
* CI RED owner notices are sent before the PR-event drain spawns any job, so a slow or refused launch no longer delays them (measured 0/12 within 120 s, median 316 s, worst 3387 s); deduplication, supersession and the one retry are unchanged (aegis-fh6.6).
* Recruitment waits six hours before retrying a failed or blocked task. Busy account admission records the refusal reason and stops the current queue drain.
* Under disk pressure, skip trees whose last reap freed no space within the sweep interval.
* Fetch and prune each repository once per reap pass across orphan and ended-tree cleanup.
* Retry kept orphan trees at most hourly, starting with the least recently tried.

* An ended ephemeral job releases its item: when the item's assignee still names the job, the ending clears it (revision-guarded; status unchanged). Torn-down jobs had left 77 open items assigned to job names with no ledger record, which kept them out of pool recruitment (aegis-dj67).
* The pool fill no longer scans the ledger under the ephemeral lock: cooling reads the records once (it was O(records^2) and held the lock 23+ minutes over 3657 records), and the pick skips closed items and items whose last task job reported done or merged. Spawn-queue notices are live wakes, not stop events, and pool launches send none (aegis-dj67).
* Configure public publication denylist patterns and optional tracker prefixes per deployment; retain generic digest checks when no list is configured and refuse unreadable policy.

* Ephemeral jobs isolate Ansible home and npm caches and use a short validated private TMPDIR (under the 108-byte Unix socket limit) with teardown cleanup.

* Ephemeral source jobs verify the kit after provisioning, record emitted task settings for every harness, and settle refused launch receipts. Repositories tracking `.mcp.json` retain their file while the job uses its verified shadow kit (aegis-j0g9).
* Require child suffixes or exact tracker proof for bare four-character item IDs, allowing ordinary technical terms while refusing unreadable tracker evidence; cache each lookup for the publication attempt.

* Guard public GitHub publication against internal operational tokens in PR titles, bodies and commit messages; omit private preflight evidence from generated PR bodies and refuse unreadable target visibility.

* Workflow recruitment permits a serialized replacement after failed or blocked jobs, retains provenance without a direct graph write, and projects the exact served AgentType namespace.

* `st ops hooks check` reports a harness with no evidence of use on the host (no running process, card pinned to the host, or recent session record, including the XDG codex rollout store) as `not-in-use` on the live and firing layers, distinct from `not-checked`, never ok and never holding exit 2 (aegis-9uq.2).
* `st crew --count` reuses a successful answer for 5 minutes (`SHANTY_CREW_COUNT_TTL`, 0 disables). Each fresh answer is a crew-wide plate read, and its only consumer is a status bar (aegis-t14).
* Separate the CLI published-byte hash from its strictly witnessed reviewed summary so disjoint CLI changes do not require registry conflict repairs.

## [0.76.1](https://github.com/intigraph/shantytown/compare/v0.76.0...v0.76.1) (2027-01-02)


### Bug Fixes

* **agy:** check weekly quota before launch and add offline isolated launch candidates ([#1856](https://github.com/intigraph/shantytown/issues/1856)) ([03b6f1d](https://github.com/intigraph/shantytown/commit/03b6f1d67ad7589f41513c3d43f65b72bb642143))
* **ask:** check record type, exact options and strict JSON in signed answers ([#1942](https://github.com/intigraph/shantytown/issues/1942)) ([2bc85dc](https://github.com/intigraph/shantytown/commit/2bc85dca2e589f2dc5fbebd01e7d3521cef7b7e5))
* **cycle:** drop refusal notices from before the agent's launch ([#1933](https://github.com/intigraph/shantytown/issues/1933)) ([f6aaa9a](https://github.com/intigraph/shantytown/commit/f6aaa9afef2219ae991e7d02c97298f54760e3a3))
* **ephemeral:** keep one damaged publication receipt from ending the reap pass ([#1953](https://github.com/intigraph/shantytown/issues/1953)) ([75e5f08](https://github.com/intigraph/shantytown/commit/75e5f086ddb5c0be587c6c2f2db6fc0e50113fd2))
* **ephemeral:** keep the reap pass moving past an unusable teardown lock ([#1947](https://github.com/intigraph/shantytown/issues/1947)) ([c809d19](https://github.com/intigraph/shantytown/commit/c809d1943870da804fbfa59043491a3a3897df62))
* **items:** stop counting a deleted blocker as open ([#1935](https://github.com/intigraph/shantytown/issues/1935)) ([2ec67ec](https://github.com/intigraph/shantytown/commit/2ec67ec024cec9434e84339295e445f627b5017c))
* **jobs:** deliver a job result after the board was unreachable ([#1940](https://github.com/intigraph/shantytown/issues/1940)) ([8091d60](https://github.com/intigraph/shantytown/commit/8091d607f8f2c86f1d710ab77e8ccea0413d3cb5))
* **publication:** prove a changed fixture checksum from its own tree ([#1943](https://github.com/intigraph/shantytown/issues/1943)) ([e6e1e50](https://github.com/intigraph/shantytown/commit/e6e1e509ef26a136e79bc5c90187e6471d1d7267))
* **review:** file the tagged follow-ups of attended reviews ([#1944](https://github.com/intigraph/shantytown/issues/1944)) ([8c3acf2](https://github.com/intigraph/shantytown/commit/8c3acf20c5a8a0418220da90218bed4263a83546))
* **stop-event:** leave an idle worker to its lead only when the lead is proven alive ([#1941](https://github.com/intigraph/shantytown/issues/1941)) ([b60bb23](https://github.com/intigraph/shantytown/commit/b60bb2308128b54a46ee9b9d141625a1d206c6d4))
* **tests:** keep a nested pytest from deleting earlier runs' files ([#1950](https://github.com/intigraph/shantytown/issues/1950)) ([1c0fe67](https://github.com/intigraph/shantytown/commit/1c0fe67f11576ae8e050dcbf56d53edd19ea2049))


### Tests

* **discard:** fail when a teardown deletes files under its lock ([#1932](https://github.com/intigraph/shantytown/issues/1932)) ([0994ec4](https://github.com/intigraph/shantytown/commit/0994ec47b07133eae4603eb2ef805d4baae0397e))
* notice five faults that no test caught ([#1934](https://github.com/intigraph/shantytown/issues/1934)) ([b282c94](https://github.com/intigraph/shantytown/commit/b282c9443f89e42e12fd20665acd03fbecd340ee))

## [0.76.0](https://github.com/intigraph/shantytown/compare/v0.75.0...v0.76.0) (2027-01-02)


### Features

* **jobs:** build and verify a standalone protected job controller ([#1926](https://github.com/intigraph/shantytown/issues/1926)) ([55ccc3e](https://github.com/intigraph/shantytown/commit/55ccc3e1855d5a0892de0924ff02c45adb819335))
* **review:** ask for an independent review when a held draft is finished ([#1937](https://github.com/intigraph/shantytown/issues/1937)) ([5dcc505](https://github.com/intigraph/shantytown/commit/5dcc5056695edb19684bcc1f300b5880abe1eb65))
* **velocity:** report eligible P0 and P1 refill demand beside the raw ready counts ([#1929](https://github.com/intigraph/shantytown/issues/1929)) ([d2ecd79](https://github.com/intigraph/shantytown/commit/d2ecd790e31d85a8c956a5cb1239cc5c8bddd00b))


### Bug Fixes

* **drain:** settle an event whose PR is closed at its own head ([#1938](https://github.com/intigraph/shantytown/issues/1938)) ([6773e90](https://github.com/intigraph/shantytown/commit/6773e90ac825b7f9a58cf34e93ac22b26c5954eb))
* **ephemeral:** keep the reap pass moving past a busy teardown ([#1918](https://github.com/intigraph/shantytown/issues/1918)) ([a06d99d](https://github.com/intigraph/shantytown/commit/a06d99d10b952284d5942e9ba1ea88a9f18fb35f))
* **feed:** leave automatic receipts out of a lead's ready work ([#1931](https://github.com/intigraph/shantytown/issues/1931)) ([a40ad3a](https://github.com/intigraph/shantytown/commit/a40ad3a9fd125a5731d41e650eab1aee9dadbec8))
* **job-scope:** count a live process that is still starting as unknown ([#1939](https://github.com/intigraph/shantytown/issues/1939)) ([a52f680](https://github.com/intigraph/shantytown/commit/a52f680824c9d3804ef6507453218055dbabb886))
* **landing:** recheck holds before arming and expose classifier pauses ([#1763](https://github.com/intigraph/shantytown/issues/1763)) ([fa270b6](https://github.com/intigraph/shantytown/commit/fa270b61a2ad91a34414de0cdc560ffbe002f80d))
* **queue:** pause a harness after repeated startup composer refusals ([#1822](https://github.com/intigraph/shantytown/issues/1822)) ([729e14e](https://github.com/intigraph/shantytown/commit/729e14ec6b6bf638a8aeeed80c9fab492923fc78))


### Tests

* stop paying for the same setup and waits in every test ([#1928](https://github.com/intigraph/shantytown/issues/1928)) ([212f06a](https://github.com/intigraph/shantytown/commit/212f06a70715b0fb96ec1c057c909c9970988e32))

## [0.75.0](https://github.com/intigraph/shantytown/compare/v0.74.0...v0.75.0) (2027-01-01)


### Features

* **publication:** record whether a requested PR title was kept or applied ([#1632](https://github.com/intigraph/shantytown/issues/1632)) ([d4fd671](https://github.com/intigraph/shantytown/commit/d4fd67137b7009eee7e29a1697d101f27b2e4799))
* **spawn:** correlate launch outcomes and logical item reads ([#1850](https://github.com/intigraph/shantytown/issues/1850)) ([10930b7](https://github.com/intigraph/shantytown/commit/10930b77e02bf25ac88404baea979dbaaa5c4d7a))


### Bug Fixes

* **input:** distinguish ambiguous Codex prompts from missing styling ([#1827](https://github.com/intigraph/shantytown/issues/1827)) ([a3e6b88](https://github.com/intigraph/shantytown/commit/a3e6b88bfbea554b2c7f491e041648543016c2d5))

## [0.74.0](https://github.com/intigraph/shantytown/compare/v0.73.3...v0.74.0) (2027-01-01)


### Features

* **storage:** reclaim idle tool caches before disk admission ([#1788](https://github.com/intigraph/shantytown/issues/1788)) ([d00d1e6](https://github.com/intigraph/shantytown/commit/d00d1e671032073c335f18f7e91d3e72df633311))


### Bug Fixes

* **ephemeral:** check the job record before a stop or teardown acts on it ([#1671](https://github.com/intigraph/shantytown/issues/1671)) ([592aa19](https://github.com/intigraph/shantytown/commit/592aa19909e28763f5f77301b362dcc3afda0e16))
* **ephemeral:** delete an ended job's files after the crew restarts, in bounded time ([#1920](https://github.com/intigraph/shantytown/issues/1920)) ([6e79164](https://github.com/intigraph/shantytown/commit/6e7916440e0bd29ec2c446a57f214caec3ea6816))
* **hooks:** keep yupana hook lines quiet on a host without yupana ([#1922](https://github.com/intigraph/shantytown/issues/1922)) ([0714841](https://github.com/intigraph/shantytown/commit/071484155c461a5e2dd06b7fa473ade51fac781a))
* **pool:** request a refill when the last job exits with no queued work ([#1810](https://github.com/intigraph/shantytown/issues/1810)) ([fa8f3f6](https://github.com/intigraph/shantytown/commit/fa8f3f6518205b95705aa1d2c71134abc0494f0a))
* **session_budget:** resolve the context window apart from thresholds ([#1650](https://github.com/intigraph/shantytown/issues/1650)) ([05efc3e](https://github.com/intigraph/shantytown/commit/05efc3e318ad931c259613e453f54b3f6211965f))


### Continuous Integration

* **forge:** run the shared direct-comparison lint beside the own one ([#1905](https://github.com/intigraph/shantytown/issues/1905)) ([dcb5b67](https://github.com/intigraph/shantytown/commit/dcb5b671ea62bd4971daa3e7abe754c2edf15ad8))

## [0.73.3](https://github.com/intigraph/shantytown/compare/v0.73.2...v0.73.3) (2027-01-01)


### Bug Fixes

* **monitoring:** renew a saved closure before it expires ([#1916](https://github.com/intigraph/shantytown/issues/1916)) ([3f5ba5c](https://github.com/intigraph/shantytown/commit/3f5ba5cabeb86f79092784fb912a8b763a57e0b9))
* **queue:** explain merged links from yielded Haul checkpoints ([#1878](https://github.com/intigraph/shantytown/issues/1878)) ([db7ffe5](https://github.com/intigraph/shantytown/commit/db7ffe545ae71c8f930c0a834a48f65e63607732))

## [0.73.2](https://github.com/intigraph/shantytown/compare/v0.73.1...v0.73.2) (2027-01-01)


### Bug Fixes

* **spawn:** count an independent approval on the pull request as a review ([#1921](https://github.com/intigraph/shantytown/issues/1921)) ([2cba210](https://github.com/intigraph/shantytown/commit/2cba2100702fcac4bacf8ac5d8c3534b63180fb6))

## [0.73.1](https://github.com/intigraph/shantytown/compare/v0.73.0...v0.73.1) (2027-01-01)


### Bug Fixes

* **codex:** warn on runtime storage pressure without removing homes ([#1798](https://github.com/intigraph/shantytown/issues/1798)) ([89ddfff](https://github.com/intigraph/shantytown/commit/89ddfff903319b28ff9094b4d804d0f76ff41bef))
* **velocity:** count shared ordinary capacity once across harnesses ([#1907](https://github.com/intigraph/shantytown/issues/1907)) ([a8cd9fc](https://github.com/intigraph/shantytown/commit/a8cd9fc9a9b8529f7cddb75a9f1d369fdad894c8))
* **velocity:** read only ready items for the crew velocity census ([#1917](https://github.com/intigraph/shantytown/issues/1917)) ([159ac63](https://github.com/intigraph/shantytown/commit/159ac63bdb019aa227856cf9b3975ccf98bfb0a6))

## [0.73.0](https://github.com/intigraph/shantytown/compare/v0.72.0...v0.73.0) (2026-12-31)


### Features

* **watch:** compare a watch to an explicit BEFORE window ([#1670](https://github.com/intigraph/shantytown/issues/1670)) ([8a34e7e](https://github.com/intigraph/shantytown/commit/8a34e7e0efbcc0ec35107fe59fbd2b8342160ec2))


### Bug Fixes

* **release:** run the release tests in parallel like CI ([#1913](https://github.com/intigraph/shantytown/issues/1913)) ([e4aad86](https://github.com/intigraph/shantytown/commit/e4aad8678d753025c15db13a5206f04e4a8cfc76))

## [0.72.0](https://github.com/intigraph/shantytown/compare/v0.71.1...v0.72.0) (2026-12-31)


### Features

* **jobs:** tell authors to test sibling failure cases before publishing ([#1899](https://github.com/intigraph/shantytown/issues/1899)) ([36a4a8b](https://github.com/intigraph/shantytown/commit/36a4a8b39e420fb448507bfd5bb01fbc1c7da041))
* **review:** let an approve release a draft that waits only for that review ([#1908](https://github.com/intigraph/shantytown/issues/1908)) ([2825cff](https://github.com/intigraph/shantytown/commit/2825cff04dd5645541cf68cd0494b4fce22f4d82))


### Bug Fixes

* **decisions:** require a proven identity before executing a signed choice ([#1910](https://github.com/intigraph/shantytown/issues/1910)) ([e1f4405](https://github.com/intigraph/shantytown/commit/e1f4405e7b8d93a5d47caa76d6f4e9eb764abdd8))
* **haul:** leave out started items while their gate waits ([#1911](https://github.com/intigraph/shantytown/issues/1911)) ([c65628b](https://github.com/intigraph/shantytown/commit/c65628b37035eb849ec4c6e98aa609bd769b8e18))
* **landing:** stop a green Forgejo landing on a review rejection recorded only on the tracker ([#1901](https://github.com/intigraph/shantytown/issues/1901)) ([462f31b](https://github.com/intigraph/shantytown/commit/462f31be55996841618fdc0420ee71a52467a3eb))
* **queue:** preserve manual haul bindings across incomplete context reads ([#1894](https://github.com/intigraph/shantytown/issues/1894)) ([6acc840](https://github.com/intigraph/shantytown/commit/6acc840d23ac605eca4bc52ed76ab9364a84be4a))

## [0.71.1](https://github.com/intigraph/shantytown/compare/v0.71.0...v0.71.1) (2026-12-31)


### Bug Fixes

* **job-scope:** count a process with an empty environment as unknown ([#1903](https://github.com/intigraph/shantytown/issues/1903)) ([d6c92f0](https://github.com/intigraph/shantytown/commit/d6c92f0a58852ac4258e36acc5e5ebd12fd3192c))


### Tests

* **job-scope:** wait for a tmux pane to exec before reading its environment ([#1902](https://github.com/intigraph/shantytown/issues/1902)) ([2359299](https://github.com/intigraph/shantytown/commit/2359299cef6b6011c4fbbcdc837ef7dc84b84727))

## [0.71.0](https://github.com/intigraph/shantytown/compare/v0.70.0...v0.71.0) (2026-12-31)


### Features

* **dream:** review PR feedback across repositories in weekly reports ([#1898](https://github.com/intigraph/shantytown/issues/1898)) ([02657a9](https://github.com/intigraph/shantytown/commit/02657a9cc8e5284ba61e3a3786eccd90ddb43fd8))
* **pool:** batch refill requests for the configured triage planner ([#1887](https://github.com/intigraph/shantytown/issues/1887)) ([55d3a8f](https://github.com/intigraph/shantytown/commit/55d3a8f019cffd2177c2a345a67001bb940c72d3))


### Bug Fixes

* **queue:** guide lost Haul inspection when membership is unverified ([5a901d3](https://github.com/intigraph/shantytown/commit/5a901d312c133f7b4b924198ecb72223c54e104c))
* **queue:** retain bound hauls when the item snapshot is unavailable ([#1888](https://github.com/intigraph/shantytown/issues/1888)) ([7c5122a](https://github.com/intigraph/shantytown/commit/7c5122a1e24c95a39b58b03fe9a3fb4d8c331359))
* **queue:** show inspection guidance for lost Haul bindings ([#1893](https://github.com/intigraph/shantytown/issues/1893)) ([5a901d3](https://github.com/intigraph/shantytown/commit/5a901d312c133f7b4b924198ecb72223c54e104c))
* **recruit:** keep the weekly lane preference when other lanes have no usage ([#1879](https://github.com/intigraph/shantytown/issues/1879)) ([457f494](https://github.com/intigraph/shantytown/commit/457f4944d85d296a5d5cc46bdb8132a161f974ed))
* **recruit:** preserve ranked P0 slots across ordinary queue backlogs ([#1877](https://github.com/intigraph/shantytown/issues/1877)) ([e414708](https://github.com/intigraph/shantytown/commit/e414708e3dc12d3d2691fa83865b3d6bb2acea9c))
* **recruit:** recheck the ready label before launching a ranked pick ([#1881](https://github.com/intigraph/shantytown/issues/1881)) ([dd1c8c0](https://github.com/intigraph/shantytown/commit/dd1c8c0755a9756b4cec5dfeba1bc54bd69c6a69))
* **seeds:** reread projections when the ephemeral change feed is missing ([#1883](https://github.com/intigraph/shantytown/issues/1883)) ([e274bcf](https://github.com/intigraph/shantytown/commit/e274bcfec074cb13b67f890edd1c6eb1285813aa))
* **startup:** redact launch incidents and route stalled pool alerts ([#1857](https://github.com/intigraph/shantytown/issues/1857)) ([c01c9f9](https://github.com/intigraph/shantytown/commit/c01c9f9ddacd4dbfd71b4ed433d6af3e58db9cbd))
* **workspace:** serialize worktree adds sharing a Git common directory ([#1895](https://github.com/intigraph/shantytown/issues/1895)) ([337e1e8](https://github.com/intigraph/shantytown/commit/337e1e828b3e2e0dd669e1c81288a24197e99cc8))


### Documentation

* **haul:** distinguish queue receipts from verified startup ([#1890](https://github.com/intigraph/shantytown/issues/1890)) ([58947ed](https://github.com/intigraph/shantytown/commit/58947ed738a70ad8363160f210ec2f45438ec352))
* **jobs:** explain how to verify uncertain result delivery ([#1892](https://github.com/intigraph/shantytown/issues/1892)) ([63f87e3](https://github.com/intigraph/shantytown/commit/63f87e3339be44c26f4daa52d08cde9418b84691))


### Tests

* **cache:** admit flight cohorts past the initial cache lock ([#1896](https://github.com/intigraph/shantytown/issues/1896)) ([e5cbb87](https://github.com/intigraph/shantytown/commit/e5cbb877d33a43f9685240f89d3e7eac74dd6b78))
* **cli:** distinguish queued Haul membership from effective context ([#1891](https://github.com/intigraph/shantytown/issues/1891)) ([f00af08](https://github.com/intigraph/shantytown/commit/f00af089099781e74797e374325685fe49e0f120))
* **notices:** cover uncertain task receipts across pane recovery ([#1889](https://github.com/intigraph/shantytown/issues/1889)) ([1503e18](https://github.com/intigraph/shantytown/commit/1503e18f18266ccdc2802f92a053b77dcf70a8a4))
* **pool:** track refill notices across reserved and general releases ([#1884](https://github.com/intigraph/shantytown/issues/1884)) ([326d34b](https://github.com/intigraph/shantytown/commit/326d34bd037bd32b4c03b912d6e36e9c6c82d976))
* **queue:** check assignment order for negative ranks a hundredth apart ([#1885](https://github.com/intigraph/shantytown/issues/1885)) ([7bd85ad](https://github.com/intigraph/shantytown/commit/7bd85ad0b8d2bc49b4155cf542b44366a8f73398))

## [0.70.0](https://github.com/intigraph/shantytown/compare/v0.69.0...v0.70.0) (2026-12-30)


### Features

* **opencode:** guard remote launch requests and isolate hook credentials ([#1847](https://github.com/intigraph/shantytown/issues/1847)) ([d3c351f](https://github.com/intigraph/shantytown/commit/d3c351ffd2368d3eb67d25e233dda46693242854))


### Bug Fixes

* **harness:** disable Claude and Codex auto-memory on managed launches ([#1837](https://github.com/intigraph/shantytown/issues/1837)) ([c1e2a98](https://github.com/intigraph/shantytown/commit/c1e2a98fd9c254d510e0b57eb424e2e5df478c0b))
* **hooks:** deliver bounded plain prompt retrievals on AGY and OpenCode ([#1866](https://github.com/intigraph/shantytown/issues/1866)) ([b41eb5c](https://github.com/intigraph/shantytown/commit/b41eb5c2f950bcd7ddeb2b6a2d388716e5ae73ba))
* **hooks:** render overlapping Stop capture declarations once ([#1865](https://github.com/intigraph/shantytown/issues/1865)) ([01092d7](https://github.com/intigraph/shantytown/commit/01092d733b2df07035531bfbd8a4c1dec01b886e))
* **notify:** track pending blocked status alerts through delivery ([#1830](https://github.com/intigraph/shantytown/issues/1830)) ([53b08ff](https://github.com/intigraph/shantytown/commit/53b08ffce791edf18cd1732d45143b033afbf858))
* **publication:** verify exact Tambo release checksums against reviewed pins ([#1854](https://github.com/intigraph/shantytown/issues/1854)) ([2d10fc5](https://github.com/intigraph/shantytown/commit/2d10fc58cfa5718540c54ef7aecf36000952671d))
* **recruit:** show safe reasons for unknown ranked ready reads ([#1870](https://github.com/intigraph/shantytown/issues/1870)) ([99d077a](https://github.com/intigraph/shantytown/commit/99d077a466c7245dc09794e051fea64df5517063))


### Tests

* **cache:** synchronize owner display readers after cache misses ([#1848](https://github.com/intigraph/shantytown/issues/1848)) ([58f419b](https://github.com/intigraph/shantytown/commit/58f419be5291b7befc0fd2f7ad0f57be4d00fc20))
* **pool:** verify and document bound haul refill capacity ([#1876](https://github.com/intigraph/shantytown/issues/1876)) ([5bdb5f7](https://github.com/intigraph/shantytown/commit/5bdb5f7cc2f0ef1138a561eea445ceff2b200944))

## [0.69.0](https://github.com/intigraph/shantytown/compare/v0.68.0...v0.69.0) (2026-12-30)


### Features

* **agy:** honor remote control for interactive crew sessions ([#1844](https://github.com/intigraph/shantytown/issues/1844)) ([5dd348e](https://github.com/intigraph/shantytown/commit/5dd348e91cfebcc58d62c9b3b503de07662c8033))
* **codex:** distinguish startup composer refusals in job records ([#1849](https://github.com/intigraph/shantytown/issues/1849)) ([25f28de](https://github.com/intigraph/shantytown/commit/25f28de67d8456dc7942fd3c76ae76caf4a56119))
* **history:** retain verified AGY session exports and refuse unverified native capture ([a028b08](https://github.com/intigraph/shantytown/commit/a028b08a2f3e2dae9ce4a28d273d5cfa4a840581))
* **history:** retain verified AGY session exports privately ([#1838](https://github.com/intigraph/shantytown/issues/1838)) ([a028b08](https://github.com/intigraph/shantytown/commit/a028b08a2f3e2dae9ce4a28d273d5cfa4a840581))
* **pool:** batch advance refill requests after queue drains ([#1821](https://github.com/intigraph/shantytown/issues/1821)) ([3330fed](https://github.com/intigraph/shantytown/commit/3330fed91cbf33287379bfd419df28bd78bb2ebd))
* **pool:** explain unused slots and queued ticket eligibility ([#1819](https://github.com/intigraph/shantytown/issues/1819)) ([ad32cfa](https://github.com/intigraph/shantytown/commit/ad32cfa04cb8a6452afc20abf7be70228016388c))
* **remote:** distinguish configured and observed remote control across harnesses ([#1846](https://github.com/intigraph/shantytown/issues/1846)) ([9ad10b4](https://github.com/intigraph/shantytown/commit/9ad10b46c91a21649acbea6f4cad9e6485150e2f))
* **review:** distinguish repeated posted comments from replayed verdicts ([#1867](https://github.com/intigraph/shantytown/issues/1867)) ([2ccce8e](https://github.com/intigraph/shantytown/commit/2ccce8e24d9f282805de301b0e1c61eba82d9dcc))
* **review:** separate blockers from private follow-ups and deduplicate verdicts ([#1855](https://github.com/intigraph/shantytown/issues/1855)) ([bf38fc9](https://github.com/intigraph/shantytown/commit/bf38fc9cf525d6be2504aae2bbbadd683eba153a))


### Bug Fixes

* **agy:** align failure classification and count redelivered calls once ([#1853](https://github.com/intigraph/shantytown/issues/1853)) ([6eee413](https://github.com/intigraph/shantytown/commit/6eee413220cb91ccd806e5c4e7e6a95b0cc8b2d1))
* **agy:** capture tool and stop events once ([#1835](https://github.com/intigraph/shantytown/issues/1835)) ([520275e](https://github.com/intigraph/shantytown/commit/520275eaffda888d8022f7790caaedf3bbafeee8))
* **agy:** honor hook denials and translate native file reads ([#1834](https://github.com/intigraph/shantytown/issues/1834)) ([7e4f128](https://github.com/intigraph/shantytown/commit/7e4f128e09a0db18cbc276d2b17e7cda52fd7812))
* **agy:** prevent repeated Stop continuations in one turn ([#1839](https://github.com/intigraph/shantytown/issues/1839)) ([e36660a](https://github.com/intigraph/shantytown/commit/e36660a2df385d30ddddd32d08f0aa200a35e7cd))
* **agy:** require successful approved MCP reads for headless reviews ([#1840](https://github.com/intigraph/shantytown/issues/1840)) ([7d7d2ed](https://github.com/intigraph/shantytown/commit/7d7d2ed0a93600ecd8ff3c5f59381c5c833472b2))
* **agy:** route normalized completions through an explicit provider hook ([#1841](https://github.com/intigraph/shantytown/issues/1841)) ([50462de](https://github.com/intigraph/shantytown/commit/50462deafea44cc810c2ca5c54d4092ae9a6ea6e))
* **agy:** verify the selected workspace before confirming first-run trust ([#1832](https://github.com/intigraph/shantytown/issues/1832)) ([2f9b060](https://github.com/intigraph/shantytown/commit/2f9b060c73eefe4e0ec5063b1c0fb6f09b3efbe1))
* **ci:** handle exits during scope inspection and extend the serial test timeout ([#1851](https://github.com/intigraph/shantytown/issues/1851)) ([4772a4d](https://github.com/intigraph/shantytown/commit/4772a4d90140be64a52e12f1d9ad237abefa8b42))
* **ci:** handle process exits during scope inspection and extend serial test time ([4772a4d](https://github.com/intigraph/shantytown/commit/4772a4d90140be64a52e12f1d9ad237abefa8b42))
* **cli:** classify Codex startup composer refusals without exposing input ([#1820](https://github.com/intigraph/shantytown/issues/1820)) ([d56d4fd](https://github.com/intigraph/shantytown/commit/d56d4fde43a591bfafa80cd824eafa1aacbec993))
* **deferrals:** stop candidate reads immediately on busy responses ([#1829](https://github.com/intigraph/shantytown/issues/1829)) ([18d08a6](https://github.com/intigraph/shantytown/commit/18d08a66f168ab652faac75d60661c251134ec77))
* **delivery:** distinguish busy deferrals and accepted queues from failed sends ([#1843](https://github.com/intigraph/shantytown/issues/1843)) ([b37dadf](https://github.com/intigraph/shantytown/commit/b37dadf0459f1b02727ea9c3d7b0e2398244bb02))
* **forge:** detect literal membership and report unsupported review providers ([#1813](https://github.com/intigraph/shantytown/issues/1813)) ([ca8bce1](https://github.com/intigraph/shantytown/commit/ca8bce18bf3152b2342d8d7cbbb0dc6d4b789020))
* **forgejo:** identify unreadable hold inventory pages safely ([#1828](https://github.com/intigraph/shantytown/issues/1828)) ([a555bb4](https://github.com/intigraph/shantytown/commit/a555bb4e5a55983acc7029047331959917ab63db))
* **hooks:** project worker patch and configured MCP guards for Codex ([#1836](https://github.com/intigraph/shantytown/issues/1836)) ([8b45527](https://github.com/intigraph/shantytown/commit/8b45527c2ab74c76e41fd78f011ccf1dd424f2ef))
* **jobs:** guard AGY task settings and tool calls against unqualified read-only mode ([#1831](https://github.com/intigraph/shantytown/issues/1831)) ([35f6353](https://github.com/intigraph/shantytown/commit/35f635332833f5f243222deb7541ca6e2b40b78a))
* **notices:** batch successful P0 results for opted-in recipients ([#1858](https://github.com/intigraph/shantytown/issues/1858)) ([e0eac99](https://github.com/intigraph/shantytown/commit/e0eac996bccdda767c7f90ad5ce79e7a47be244f))
* **notices:** skip recovery for exact pane receipts ([#1861](https://github.com/intigraph/shantytown/issues/1861)) ([4f39ebc](https://github.com/intigraph/shantytown/commit/4f39ebc5f814a83930bca223e35e9aeb32c1f0b7))
* **notify:** reconcile uncertain quiet-time submissions without retyping ([#1859](https://github.com/intigraph/shantytown/issues/1859)) ([5031a87](https://github.com/intigraph/shantytown/commit/5031a87473b4b3a937a436044cd4a6804f5434f1))
* **recruit:** restrict ranked refill to labelled, unattempted tasks ([#1868](https://github.com/intigraph/shantytown/issues/1868)) ([62e5487](https://github.com/intigraph/shantytown/commit/62e5487151fd62d4eb2838f49c2c734774be5539))
* **review:** skip binding change requests for confirmed self-reviews ([#1825](https://github.com/intigraph/shantytown/issues/1825)) ([cdc1931](https://github.com/intigraph/shantytown/commit/cdc19316ea6f92a0b68ff466f3ca8313dad13d46))
* **startup:** keep private Claude memory out of Codex session anchors ([#1842](https://github.com/intigraph/shantytown/issues/1842)) ([20dc25d](https://github.com/intigraph/shantytown/commit/20dc25dac27067e9db0b741af53afadbed8b453f))
* **tmux:** start detached ephemeral jobs at 160x88 by default ([#1852](https://github.com/intigraph/shantytown/issues/1852)) ([a130de4](https://github.com/intigraph/shantytown/commit/a130de467b91671decf3d263c13053ceb2fb3646))
* **velocity:** verify a second counted page of Forgejo pulls ([#1823](https://github.com/intigraph/shantytown/issues/1823)) ([9323185](https://github.com/intigraph/shantytown/commit/932318556464f8768d1cf6347e3286eba76b1ec4))
* **workspace:** avoid shared Git config writes during parallel launches ([#1818](https://github.com/intigraph/shantytown/issues/1818)) ([7b4532e](https://github.com/intigraph/shantytown/commit/7b4532e61d13c2f9b3f41546d958a34fb59a9111))


### Documentation

* **harnesses:** add qualification checklist and OpenCode gap matrix ([#1860](https://github.com/intigraph/shantytown/issues/1860)) ([2bf7a39](https://github.com/intigraph/shantytown/commit/2bf7a3954cb8ae9747bbe58c2623333924bac266))
* **harnesses:** explain remote control and device verification ([#1845](https://github.com/intigraph/shantytown/issues/1845)) ([4c0e4c5](https://github.com/intigraph/shantytown/commit/4c0e4c5960c4802c2f7100fefa240adfc492f8d4))
* **pool:** explain why ready tasks can leave slots idle ([#1874](https://github.com/intigraph/shantytown/issues/1874)) ([67776bd](https://github.com/intigraph/shantytown/commit/67776bd90556c76fbe64a04f246bb959e7e2bc7f))


### Tests

* **agy:** deny advertised query under a search-only job grant ([#1871](https://github.com/intigraph/shantytown/issues/1871)) ([4eb9c05](https://github.com/intigraph/shantytown/commit/4eb9c056abfcebfa840cf88972dcaf9af14d983e))
* **ephemeral:** refill an empty queue after the last slot release ([#1869](https://github.com/intigraph/shantytown/issues/1869)) ([7683be1](https://github.com/intigraph/shantytown/commit/7683be14f04cce66736c1064753371d216e84dec))
* **harness:** compare Claude Code, Codex and AGY hook contracts ([#1833](https://github.com/intigraph/shantytown/issues/1833)) ([541840f](https://github.com/intigraph/shantytown/commit/541840f59810df0d95897a04bdebed1988804945))
* **hooks:** trace Bobbin prompt context through four harness adapters ([#1864](https://github.com/intigraph/shantytown/issues/1864)) ([2d6f354](https://github.com/intigraph/shantytown/commit/2d6f354cc504e36ede4ae8a553903a54915a3c3c))
* **opencode:** verify patch refusal before policy dispatch ([#1863](https://github.com/intigraph/shantytown/issues/1863)) ([ae24cd6](https://github.com/intigraph/shantytown/commit/ae24cd6c718bee82daa957e272606b40683266c2))
* **opencode:** verify worker bridge selection across relaunches ([#1862](https://github.com/intigraph/shantytown/issues/1862)) ([2482094](https://github.com/intigraph/shantytown/commit/2482094070962b1b2f373576318bd876b1e40068))
* **recruit:** verify sprint eligibility across duplicate release drains ([#1873](https://github.com/intigraph/shantytown/issues/1873)) ([30b801f](https://github.com/intigraph/shantytown/commit/30b801fd4ec898d96f3c5e6083b2b2f0253e9617))

## [0.68.0](https://github.com/intigraph/shantytown/compare/v0.67.1...v0.68.0) (2026-12-28)


### Features

* **agy:** bind headless reviews to the live job and report receipt ([#1815](https://github.com/intigraph/shantytown/issues/1815)) ([ed73f2d](https://github.com/intigraph/shantytown/commit/ed73f2dce1f38582bf04593bd80babb8bd3910bf))


### Bug Fixes

* **events:** retain changes-requested attribution through launch and retry ([#1817](https://github.com/intigraph/shantytown/issues/1817)) ([210f509](https://github.com/intigraph/shantytown/commit/210f50970e3d659f7950292ff6e4c17986c4e48e))

## [0.67.1](https://github.com/intigraph/shantytown/compare/v0.67.0...v0.67.1) (2026-12-28)


### Bug Fixes

* **notices:** recover unconfirmed pane results on the next eligible turn ([#1809](https://github.com/intigraph/shantytown/issues/1809)) ([c660730](https://github.com/intigraph/shantytown/commit/c66073096aa3fb96dfeebb2e18139761ddcecace))


### Documentation

* **roles:** define the local handoff for cross-host task requests ([#1807](https://github.com/intigraph/shantytown/issues/1807)) ([73ae246](https://github.com/intigraph/shantytown/commit/73ae2466555e11b1f1e31293b4c9ac79aecedb8c))

## [0.67.0](https://github.com/intigraph/shantytown/compare/v0.66.0...v0.67.0) (2026-12-28)


### Features

* **jobs:** limit test trees and record scratch usage after report delivery ([#1765](https://github.com/intigraph/shantytown/issues/1765)) ([fbad045](https://github.com/intigraph/shantytown/commit/fbad045b843460449e79ab5a5204614822a8be93))


### Bug Fixes

* **admission:** retain disk pressure holds until both averages clear ([#1796](https://github.com/intigraph/shantytown/issues/1796)) ([faccd5b](https://github.com/intigraph/shantytown/commit/faccd5bf40ffa0844e753d0e59586344f4029d01))
* **cleanup:** retain review records and verify recordless worktrees ([#1773](https://github.com/intigraph/shantytown/issues/1773)) ([3202a6f](https://github.com/intigraph/shantytown/commit/3202a6f079b53c34e55c616a24be357c346f06d2))
* **codex:** pin local jobs to the worker release before model checks ([#1792](https://github.com/intigraph/shantytown/issues/1792)) ([59d269e](https://github.com/intigraph/shantytown/commit/59d269e47efd06fe019e5784d3877982e0abc359))
* **cycle:** check the running harness before serving a relaunch ([#1797](https://github.com/intigraph/shantytown/issues/1797)) ([80d6529](https://github.com/intigraph/shantytown/commit/80d6529920e95f95bd4115bbed0573295303469b))
* **dispatch:** revalidate ready-work capacity waits on slot release ([#1795](https://github.com/intigraph/shantytown/issues/1795)) ([38ec32b](https://github.com/intigraph/shantytown/commit/38ec32bbf655b7212a5b0fd6f6d6ddea2cbe1df9))
* **launcher:** resolve archived review scopes from full records ([#1804](https://github.com/intigraph/shantytown/issues/1804)) ([7a360af](https://github.com/intigraph/shantytown/commit/7a360af742009be729d19a77df05e662394d7266))
* **preflight:** include overlap advice without a separate PR comment ([#1801](https://github.com/intigraph/shantytown/issues/1801)) ([4e12ad9](https://github.com/intigraph/shantytown/commit/4e12ad99a427808905a8ace32430ac2b56cbac9c))
* **publication:** distinguish manual and protected holds from ordinary review ([#1802](https://github.com/intigraph/shantytown/issues/1802)) ([bc64913](https://github.com/intigraph/shantytown/commit/bc64913e1e5e10b96c0109acf7fa674e38d36ce1))
* **publication:** validate public PyPI checksums in uv script locks ([#1791](https://github.com/intigraph/shantytown/issues/1791)) ([cf37b6f](https://github.com/intigraph/shantytown/commit/cf37b6faf4ca8801ea03e76a648b43c8792b9050))
* **review:** bind approval handoff to the launch and prevent replay ([#1800](https://github.com/intigraph/shantytown/issues/1800)) ([34d3f7d](https://github.com/intigraph/shantytown/commit/34d3f7d0cf50ff73f464591af0e549aa7542f40a))
* **review:** bound crew follow-ups after repeated change requests ([#1805](https://github.com/intigraph/shantytown/issues/1805)) ([db662a6](https://github.com/intigraph/shantytown/commit/db662a61a56a9dbadeaebde03ed9cd085a227fd7))
* **spawn:** carry long requirements and verify selected Codex tools ([#1806](https://github.com/intigraph/shantytown/issues/1806)) ([86ead18](https://github.com/intigraph/shantytown/commit/86ead18c3bf560c768ea7251f922157779a1df85))
* **stop:** count task openings left after queued launches ([#1794](https://github.com/intigraph/shantytown/issues/1794)) ([0a2ccc7](https://github.com/intigraph/shantytown/commit/0a2ccc7068a59061fc99208e9548ae68f01716ad))


### Code Refactoring

* **forge:** centralize provider decisions and lint direct comparisons ([#1567](https://github.com/intigraph/shantytown/issues/1567)) ([91c3474](https://github.com/intigraph/shantytown/commit/91c3474a0ed1e69f70ccd6201dbc0100e7f28074))

## [0.66.0](https://github.com/intigraph/shantytown/compare/v0.65.0...v0.66.0) (2026-12-27)


### Features

* **admission:** hold new work while the disk is the bottleneck ([#1707](https://github.com/intigraph/shantytown/issues/1707)) ([319af67](https://github.com/intigraph/shantytown/commit/319af67c71169717d7f044fba525b0816be5bf2f))
* **anchor:** tell standing crew to turn their plate into ephemeral jobs ([#1679](https://github.com/intigraph/shantytown/issues/1679)) ([29679db](https://github.com/intigraph/shantytown/commit/29679dbf5c59cc2e8df44b8c410cd83f2b70478e))
* **ask:** show an Ask's signed answer apart from its status ([#1678](https://github.com/intigraph/shantytown/issues/1678)) ([3b74991](https://github.com/intigraph/shantytown/commit/3b74991ff5349fe19498d96a40cb927c22c0419b))
* **cleanup:** remove the Claude Code scratch folder of an ended job ([#1616](https://github.com/intigraph/shantytown/issues/1616)) ([d1752b4](https://github.com/intigraph/shantytown/commit/d1752b4ab79457c8265d0937e7d834c997b8c992))
* **config:** neutral defaults, help and messages after a fresh install ([#1653](https://github.com/intigraph/shantytown/issues/1653)) ([01f8323](https://github.com/intigraph/shantytown/commit/01f83236b9c9c3952720a707b7245ab8dac88da9))
* **disk:** clear shared tool caches when free space nears the job floor ([#1677](https://github.com/intigraph/shantytown/issues/1677)) ([ef3058b](https://github.com/intigraph/shantytown/commit/ef3058b000f1951116c0f75d702862296cf98059))
* **doctor:** show failing host-declared local checks in st ops doctor and st anchor ([#1647](https://github.com/intigraph/shantytown/issues/1647)) ([bdf81c1](https://github.com/intigraph/shantytown/commit/bdf81c197243cd96c0960ca469b2530eef2f427c))
* **dream:** drain standing agents at weekly usage thresholds ([#1780](https://github.com/intigraph/shantytown/issues/1780)) ([41d1f5b](https://github.com/intigraph/shantytown/commit/41d1f5b5f150fa9c765d83c71c4e5237d54b4c1b))
* **ephemeral:** a task job claims its work item and settles it when it ends ([#1681](https://github.com/intigraph/shantytown/issues/1681)) ([bbdf6d2](https://github.com/intigraph/shantytown/commit/bbdf6d288359623529cdf36500dbaeb974c52f52))
* **ephemeral:** allow attended apply jobs when the deployment opts in ([#1676](https://github.com/intigraph/shantytown/issues/1676)) ([8c3759a](https://github.com/intigraph/shantytown/commit/8c3759a286bd3b4e21b95f1d4ef5b5a1faba9e9a))
* **ephemeral:** allow bounded alternate scratch for Codex source jobs ([#1769](https://github.com/intigraph/shantytown/issues/1769)) ([0bc6965](https://github.com/intigraph/shantytown/commit/0bc69653f1257a9e3417ffd9b45c1b798c0fc68f))
* **ephemeral:** declared review-only hosts report landing elsewhere ([#1668](https://github.com/intigraph/shantytown/issues/1668)) ([8e1c636](https://github.com/intigraph/shantytown/commit/8e1c6369e474408ae63aab1eb21122aab6268781))
* **ephemeral:** deny root in job harness settings unless the administrator allows it ([#1682](https://github.com/intigraph/shantytown/issues/1682)) ([689db30](https://github.com/intigraph/shantytown/commit/689db303cf5f81a5abf1ab723ba00648b99938c9))
* **ephemeral:** emit and check the root denies for unattended-UID jobs ([#1710](https://github.com/intigraph/shantytown/issues/1710)) ([dd9f096](https://github.com/intigraph/shantytown/commit/dd9f09601b6725dcf8c5e41a0c23cb86d81e4c68))
* **ephemeral:** hold a job's pull request from the moment it opens ([#1672](https://github.com/intigraph/shantytown/issues/1672)) ([4141115](https://github.com/intigraph/shantytown/commit/41411157470699fc796fc41f7996679876a5fb08))
* **ephemeral:** job end reports name the Quipu entities the work used ([#1646](https://github.com/intigraph/shantytown/issues/1646)) ([690b401](https://github.com/intigraph/shantytown/commit/690b40192add47dc4f39d1ca54f5398f5b50ca33))
* **ephemeral:** keep each unverified Codex launch countable after a requeue ([#1629](https://github.com/intigraph/shantytown/issues/1629)) ([85463be](https://github.com/intigraph/shantytown/commit/85463becdb338241165ad8ea9d608b0c093a8f7d))
* **ephemeral:** keep pool slots that only P0 jobs may use ([#1731](https://github.com/intigraph/shantytown/issues/1731)) ([c6b59b7](https://github.com/intigraph/shantytown/commit/c6b59b740bea43159f17e2322d7af22507c14d27))
* **ephemeral:** label an item whose job said part, so its merge leaves it open ([#1738](https://github.com/intigraph/shantytown/issues/1738)) ([04aa4db](https://github.com/intigraph/shantytown/commit/04aa4db80aae715cd90bd460464d8fb679645a78))
* **ephemeral:** let named crew roles queue jobs and let an apply wait for a slot ([#1680](https://github.com/intigraph/shantytown/issues/1680)) ([bf7b809](https://github.com/intigraph/shantytown/commit/bf7b8090d4757b6fac4f666b96e4dc8d6c2dd8e9))
* **ephemeral:** name the session process in the job record ([#1733](https://github.com/intigraph/shantytown/issues/1733)) ([da24b81](https://github.com/intigraph/shantytown/commit/da24b81c7e5a75909fa4cecb734e6835dc0403c6))
* **ephemeral:** open a job's pull request held when it changes a listed path ([#1720](https://github.com/intigraph/shantytown/issues/1720)) ([46c978d](https://github.com/intigraph/shantytown/commit/46c978debb89e40b0697aac2b1fc2d613b0b5413))
* **ephemeral:** plain job names behind a setting ([#1656](https://github.com/intigraph/shantytown/issues/1656)) ([90d0d26](https://github.com/intigraph/shantytown/commit/90d0d26f504fe63c4a33841fc2be67edc503410f))
* **ephemeral:** record a job's prompt size and name the item on its Quipu reads ([#1642](https://github.com/intigraph/shantytown/issues/1642)) ([2c10622](https://github.com/intigraph/shantytown/commit/2c10622d137361e5effcd79c47ae9dba3c42d336))
* **ephemeral:** refuse logins on other hosts from a job ([#1694](https://github.com/intigraph/shantytown/issues/1694)) ([90ce909](https://github.com/intigraph/shantytown/commit/90ce9098c72f31d45acd519c2e3fd6d860fcadb6))
* **ephemeral:** refuse the report of a job that changed its own harness settings ([#1713](https://github.com/intigraph/shantytown/issues/1713)) ([e5fd2e9](https://github.com/intigraph/shantytown/commit/e5fd2e91fc154a31c819550b0bc3361cc1f5ea56))
* **ephemeral:** share verified publication bindings on closed job results ([#1768](https://github.com/intigraph/shantytown/issues/1768)) ([c6d57ad](https://github.com/intigraph/shantytown/commit/c6d57adcaf4d873233aa02c5870004be91907cf9))
* **ephemeral:** show when a host gives its jobs root ([#1700](https://github.com/intigraph/shantytown/issues/1700)) ([9e4b503](https://github.com/intigraph/shantytown/commit/9e4b503ee092c04927d5b239fa6620e87bd083a1))
* **ephemeral:** show when a host gives its jobs root, and say refused means stop ([9e4b503](https://github.com/intigraph/shantytown/commit/9e4b503ee092c04927d5b239fa6620e87bd083a1))
* **ephemeral:** support an optional per-job CPU quota ([#1759](https://github.com/intigraph/shantytown/issues/1759)) ([66bdf41](https://github.com/intigraph/shantytown/commit/66bdf41d9aed29baf8c3626aeb4656d371c8a8bb))
* **ephemeral:** version the job identity record from launch ([#1774](https://github.com/intigraph/shantytown/issues/1774)) ([ac46c66](https://github.com/intigraph/shantytown/commit/ac46c66f7c9d652caf05159e339634f727a6b63c))
* **metrics:** publish unread blocker and operator spellings per host ([#1778](https://github.com/intigraph/shantytown/issues/1778)) ([c76bcda](https://github.com/intigraph/shantytown/commit/c76bcdac1cc4bdb1932e42b5f609fd5234713271))
* **notices:** bundle routine job and lead notifications by recipient ([#1783](https://github.com/intigraph/shantytown/issues/1783)) ([d310c92](https://github.com/intigraph/shantytown/commit/d310c92218f900e34381ff87f932359fc1a85006))
* **pr:** explain merge holds and retry missing comments ([#1740](https://github.com/intigraph/shantytown/issues/1740)) ([af76831](https://github.com/intigraph/shantytown/commit/af76831b385aa5ceb9557f78ab5ed758a59a21ca))
* **queue:** follow current item priority when filling free slots ([#1743](https://github.com/intigraph/shantytown/issues/1743)) ([b1bcdf5](https://github.com/intigraph/shantytown/commit/b1bcdf5d3b26259dce923b628ee63a49837c1f65))
* **review:** compare verified pull request heads and explain held checks ([#1747](https://github.com/intigraph/shantytown/issues/1747)) ([1ec567a](https://github.com/intigraph/shantytown/commit/1ec567a3113bc10c7646d2f562f4bfebf7bada80))
* **review:** the controller posts the Forgejo verdict comment with its own credential ([#1689](https://github.com/intigraph/shantytown/issues/1689)) ([a1e9185](https://github.com/intigraph/shantytown/commit/a1e9185cf2bdd8e912ed0905cf4e587a2c8ed81c))
* **scripts:** check what a fresh install shows for deployment names ([#1645](https://github.com/intigraph/shantytown/issues/1645)) ([7e43afd](https://github.com/intigraph/shantytown/commit/7e43afdc61ec9797e3ad82db6b715742f5a78f83))
* **spawn:** keep showing a job start that nothing replaced ([#1714](https://github.com/intigraph/shantytown/issues/1714)) ([a0adf0f](https://github.com/intigraph/shantytown/commit/a0adf0f0cd26ddc0a5cb0ac5ac81ef6a034ad647))
* **spawn:** let one disk-reclaim job launch below the disk floor ([#1724](https://github.com/intigraph/shantytown/issues/1724)) ([dd9bdbf](https://github.com/intigraph/shantytown/commit/dd9bdbfccfc8d540384de9795bf640062660b6d8))
* **spawn:** list and alert on start tickets that nothing replaced ([#1725](https://github.com/intigraph/shantytown/issues/1725)) ([625b2bb](https://github.com/intigraph/shantytown/commit/625b2bbb41530bda79816f15710ceeb517789b7e))
* **usage:** recount earlier-counting ledger records and stats tokens rows ([#1665](https://github.com/intigraph/shantytown/issues/1665)) ([e4a6f39](https://github.com/intigraph/shantytown/commit/e4a6f39fedb8dd44e79925022170479204f42a62))
* **velocity:** report waiting pull requests and runnable lead work ([#1790](https://github.com/intigraph/shantytown/issues/1790)) ([e72e82d](https://github.com/intigraph/shantytown/commit/e72e82d0e1b8f63435bee1fb8980793ae6eb6154))


### Bug Fixes

* **admission:** name a busy lock's holder and report one outcome for a busy spawn ([#1687](https://github.com/intigraph/shantytown/issues/1687)) ([5743f69](https://github.com/intigraph/shantytown/commit/5743f69d5b4719f92c3f3082c7e115f7425a74f0))
* **advisory:** treat killpg EPERM on a dead group as gone (macOS) ([#1658](https://github.com/intigraph/shantytown/issues/1658)) ([25f475d](https://github.com/intigraph/shantytown/commit/25f475d8b436782b6d62ecc6ca46bd434ee4d755))
* **anchor:** name apply jobs only where they can start ([#1686](https://github.com/intigraph/shantytown/issues/1686)) ([ad31f7b](https://github.com/intigraph/shantytown/commit/ad31f7bcf87027d33b150bfc257af247a372271e))
* **archive:** release finished jobs when terminal reconciliation is disabled ([#1742](https://github.com/intigraph/shantytown/issues/1742)) ([de6a41e](https://github.com/intigraph/shantytown/commit/de6a41eee8a434c156aa704d9cc5e915117de89c))
* **auto-merge:** disarm on a hold set after the arm and re-arm when it is lifted ([#1690](https://github.com/intigraph/shantytown/issues/1690)) ([e99668e](https://github.com/intigraph/shantytown/commit/e99668edaf1750055aee37e6cb95085f1cc9e444))
* **ci:** stop reading a superseded run's aggregate failure as red ([#1727](https://github.com/intigraph/shantytown/issues/1727)) ([6fc18b4](https://github.com/intigraph/shantytown/commit/6fc18b4d7172efdc17cad25d63eaaea5053f626a))
* **ci:** synchronize readiness and confirm isolated failures before suite replay ([#1785](https://github.com/intigraph/shantytown/issues/1785)) ([afd699a](https://github.com/intigraph/shantytown/commit/afd699aca47454e54617a1fff820e5d5c6fa4847))
* **cleanup:** release ended job trees that hold only install metadata ([#1627](https://github.com/intigraph/shantytown/issues/1627)) ([5b9dd1b](https://github.com/intigraph/shantytown/commit/5b9dd1b136b4df8d56eac6a2f1a659ef31104b0f))
* **cleanup:** release self-ignored caches, name record-less orphans, settle the end-of-job probe ([#1639](https://github.com/intigraph/shantytown/issues/1639)) ([00e25c1](https://github.com/intigraph/shantytown/commit/00e25c1c9a3c38f4076f7514fa1b6a0423417408))
* **cleanup:** tell on macOS whether a worktree is in use ([#1634](https://github.com/intigraph/shantytown/issues/1634)) ([4c1ccdc](https://github.com/intigraph/shantytown/commit/4c1ccdca02841c9bc4ac3331ea562d58b246cb0e))
* **codex_ready:** report a stalled or racing probe timeout as not-ready ([#1663](https://github.com/intigraph/shantytown/issues/1663)) ([6fa3ace](https://github.com/intigraph/shantytown/commit/6fa3aceab19b703941c1cc66e130752f00c2bbd4))
* **codex:** keep native Quipu headers when filtering job settings at launch ([#1771](https://github.com/intigraph/shantytown/issues/1771)) ([191b83f](https://github.com/intigraph/shantytown/commit/191b83f9d43994cabd251fada0551d9e1d9cb8e8))
* **codex:** name a signed-out Codex at launch and hold Codex admission ([#1675](https://github.com/intigraph/shantytown/issues/1675)) ([9bfb007](https://github.com/intigraph/shantytown/commit/9bfb007ab832d1d54424318b87e923436d976170))
* **cycle:** do not resume work a future gate still holds ([#1739](https://github.com/intigraph/shantytown/issues/1739)) ([a6042e0](https://github.com/intigraph/shantytown/commit/a6042e0f9acf77af6b4be65bf651aa22f1c47949))
* **drain:** find the item of a pull request whose job ran on another host ([#1730](https://github.com/intigraph/shantytown/issues/1730)) ([b0cce39](https://github.com/intigraph/shantytown/commit/b0cce39a8ae189366cec2e9203cb59499d0188a5))
* **entities-used:** warn on protected-account reports and on seed close reasons ([#1654](https://github.com/intigraph/shantytown/issues/1654)) ([a6a5da6](https://github.com/intigraph/shantytown/commit/a6a5da65cdc6d32f378666c4914b62c1fc5a8895))
* **ephemeral:** accept a paste-label tail cut before its count when job text follows ([#1704](https://github.com/intigraph/shantytown/issues/1704)) ([c7833d6](https://github.com/intigraph/shantytown/commit/c7833d68361d2c515152ce93901b3c2e0d7abb2c))
* **ephemeral:** deliver finished haul members and the full note on every handoff ([#1628](https://github.com/intigraph/shantytown/issues/1628)) ([de7ba02](https://github.com/intigraph/shantytown/commit/de7ba021f8a843b67044761de09e8b17e3a00732))
* **ephemeral:** give each Claude job a uv cache that leaves with its worktree ([#1737](https://github.com/intigraph/shantytown/issues/1737)) ([becad94](https://github.com/intigraph/shantytown/commit/becad94e749fb0e98f6f5f07fcae1db4be26547b))
* **ephemeral:** give jobs the exact query for one directive ([#1691](https://github.com/intigraph/shantytown/issues/1691)) ([ed70945](https://github.com/intigraph/shantytown/commit/ed70945bd84aaf41462c57b0334d256318b9c970))
* **ephemeral:** honour a main-only brief and show comments and criteria to jobs ([#1635](https://github.com/intigraph/shantytown/issues/1635)) ([04c7704](https://github.com/intigraph/shantytown/commit/04c770480fc57f1776884a4e07d23b42b2ee930a))
* **ephemeral:** keep an item open while its work is only on a pushed branch ([#1703](https://github.com/intigraph/shantytown/issues/1703)) ([5490934](https://github.com/intigraph/shantytown/commit/549093477c3fc3c981f9f48cf5c7407150bf9363))
* **ephemeral:** make --no-pr cover the end publication of a task job ([#1648](https://github.com/intigraph/shantytown/issues/1648)) ([a7ad08c](https://github.com/intigraph/shantytown/commit/a7ad08c6ff7bf35d4fccf3fb3f1946e9e3ad9ff3))
* **ephemeral:** preserve job and task attribution on native Quipu reads ([#1744](https://github.com/intigraph/shantytown/issues/1744)) ([73d75c6](https://github.com/intigraph/shantytown/commit/73d75c6a889fa1d64f3e19cb31e1d9d29e0c4669))
* **ephemeral:** read a settled paste-label head with no tail as the job's own label ([#1723](https://github.com/intigraph/shantytown/issues/1723)) ([85e9b9e](https://github.com/intigraph/shantytown/commit/85e9b9eacb4796581bcce78430d9b3c4ce3e203e))
* **ephemeral:** recognise Claude Code's paste label when the row wrap cuts it ([#1659](https://github.com/intigraph/shantytown/issues/1659)) ([e3033d8](https://github.com/intigraph/shantytown/commit/e3033d89f0b7f7a89a82a24cb82f1694d651ee9e))
* **ephemeral:** refuse a queued allow_root the controller did not grant ([#1711](https://github.com/intigraph/shantytown/issues/1711)) ([e2f5f18](https://github.com/intigraph/shantytown/commit/e2f5f184f2b411013635537c86c6a26e67de0324))
* **ephemeral:** refuse fleet writes and pushes from inside a job ([#1729](https://github.com/intigraph/shantytown/issues/1729)) ([a4dfbc8](https://github.com/intigraph/shantytown/commit/a4dfbc8828f5488a76ec60dc89e9cfda5805a6b0))
* **ephemeral:** retry the ledger lock create on macOS's spurious ENOENT ([#1640](https://github.com/intigraph/shantytown/issues/1640)) ([6330f7b](https://github.com/intigraph/shantytown/commit/6330f7b60c5d793ddb87a214524b18b377e79964))
* **ephemeral:** skip routine start wakes and acknowledge confirmed job results ([#1752](https://github.com/intigraph/shantytown/issues/1752)) ([671192b](https://github.com/intigraph/shantytown/commit/671192b375e0a08a40e56abd2f9ed701f455f341))
* **ephemeral:** start queued jobs in priority order ([#1692](https://github.com/intigraph/shantytown/issues/1692)) ([99d6c4c](https://github.com/intigraph/shantytown/commit/99d6c4c0a66fe5dc1f4de94fbd686f1ee8491869))
* **ephemeral:** start the end-of-job teardown outside the job's own tree ([#1651](https://github.com/intigraph/shantytown/issues/1651)) ([2f08738](https://github.com/intigraph/shantytown/commit/2f0873875d4cbb7e641d8d500f0fb4914992ba9d))
* **ephemeral:** stop detached processes after job reporting ([#1775](https://github.com/intigraph/shantytown/issues/1775)) ([06db278](https://github.com/intigraph/shantytown/commit/06db278de2e5563b264869124ddd11d7f3efb6e2))
* **ephemeral:** stop what a finished job left running in its own scope ([#1697](https://github.com/intigraph/shantytown/issues/1697)) ([6205576](https://github.com/intigraph/shantytown/commit/62055766b787c6d248e68f0be041849480af8c66))
* **feed:** skip type-only ops records in dispatch, hauls, plates and st go ([#1644](https://github.com/intigraph/shantytown/issues/1644)) ([bb7db5e](https://github.com/intigraph/shantytown/commit/bb7db5efb90ce4f7d1821cae62aca77af257fc05))
* **forgejo:** add draft hold labels through the controller ([#1770](https://github.com/intigraph/shantytown/issues/1770)) ([1b1582e](https://github.com/intigraph/shantytown/commit/1b1582e457ce1536d11578ad6cf50bfa58217583))
* **forgejo:** retry rate-limited idempotent reads with a bounded budget ([#1667](https://github.com/intigraph/shantytown/issues/1667)) ([288fd5b](https://github.com/intigraph/shantytown/commit/288fd5bea778b9c9d32086746308ef801e65e7fc))
* **governor:** debounce unknown crew notices and bound delivery per probe ([#1767](https://github.com/intigraph/shantytown/issues/1767)) ([d7ad376](https://github.com/intigraph/shantytown/commit/d7ad376426c7175fa688f83a5fa016b7c41f5588))
* **guard:** read gitleaks findings from a temp report ([#1674](https://github.com/intigraph/shantytown/issues/1674)) ([b71c53e](https://github.com/intigraph/shantytown/commit/b71c53e85d8b50d3566a5a74e86154a26085e4de))
* **harness:** keep ephemeral jobs local when Remote Control is enabled ([#1745](https://github.com/intigraph/shantytown/issues/1745)) ([5cd9f65](https://github.com/intigraph/shantytown/commit/5cd9f655f0f1ffcd50cfc073f1433b1d3f2daedd))
* **haul:** allow blocked handoff before the first member starts ([#1758](https://github.com/intigraph/shantytown/issues/1758)) ([9bb3d66](https://github.com/intigraph/shantytown/commit/9bb3d669d9feb9d5faf28a130801a111c6f80b96))
* **haul:** yield to a higher-ranked ticket that waits for the slot ([#1722](https://github.com/intigraph/shantytown/issues/1722)) ([27cd4fe](https://github.com/intigraph/shantytown/commit/27cd4fedbcd86af68d104e67a5e1159c99d6245f))
* **idle-census:** read an unclear pane once more and name the worker ([#1698](https://github.com/intigraph/shantytown/issues/1698)) ([5217aef](https://github.com/intigraph/shantytown/commit/5217aef88e0ba734cd9690cf595840e498235d68))
* **job-broker:** give every plain job name its own signer identity ([#1706](https://github.com/intigraph/shantytown/issues/1706)) ([40cdcf4](https://github.com/intigraph/shantytown/commit/40cdcf4e25296619b9abac0be7b624c867556883))
* **job-validation:** end the check's process tree at the limit and fit a complete suite ([#1636](https://github.com/intigraph/shantytown/issues/1636)) ([86e0c2d](https://github.com/intigraph/shantytown/commit/86e0c2d2a608461b159df7fa55aba6d74c0c0b24))
* **job-validation:** refuse a focused run that ran no test ([#1685](https://github.com/intigraph/shantytown/issues/1685)) ([d9ed2d2](https://github.com/intigraph/shantytown/commit/d9ed2d25b5013aa6ae5680a0c2a8ce76fcc3b2e7))
* **jobs:** allow corrected reports and remind idle jobs once ([#1735](https://github.com/intigraph/shantytown/issues/1735)) ([d2a5a09](https://github.com/intigraph/shantytown/commit/d2a5a097172a1ab9449f16cec81b8aa3c04e8c26))
* **jobs:** cap each job's test workers at its share of the host ([#1715](https://github.com/intigraph/shantytown/issues/1715)) ([e06d187](https://github.com/intigraph/shantytown/commit/e06d1871509d674c4e95cc23f407f563e383799c))
* **jobs:** decide whether main moved against a freshly fetched origin/main ([#1717](https://github.com/intigraph/shantytown/issues/1717)) ([586bd0e](https://github.com/intigraph/shantytown/commit/586bd0e08e78eb73cfe7dcca7e513de3f01395d8))
* **jobs:** let a read-only job read a hold ([#1728](https://github.com/intigraph/shantytown/issues/1728)) ([01f79a4](https://github.com/intigraph/shantytown/commit/01f79a48aa915b9b678f2db849c196e6b253d244))
* **jobs:** remind idle local Codex jobs to submit missing reports ([#1750](https://github.com/intigraph/shantytown/issues/1750)) ([d4c54a4](https://github.com/intigraph/shantytown/commit/d4c54a421d96b1ffd3f14f93eba593dd207fc1e1))
* **jobs:** submit Codex reports through a private summary file ([#1782](https://github.com/intigraph/shantytown/issues/1782)) ([0270235](https://github.com/intigraph/shantytown/commit/0270235ebe6f6ad68a6f4e97c6b0048f25376ea5))
* **launch-line:** a paused launch no longer passes a more urgent one ([#1705](https://github.com/intigraph/shantytown/issues/1705)) ([f3b1281](https://github.com/intigraph/shantytown/commit/f3b12819f07347b715e30dc48aa1deae1af67d7f))
* **launch:** remove dead scope drop-ins and wait for a late pane scope ([#1684](https://github.com/intigraph/shantytown/issues/1684)) ([bbef3d7](https://github.com/intigraph/shantytown/commit/bbef3d77ef6ba4c4c1c3c3815f1d03dcfa1ba22e))
* **ledger:** count each API message once ([#1643](https://github.com/intigraph/shantytown/issues/1643)) ([81f14cb](https://github.com/intigraph/shantytown/commit/81f14cbda7d90acd2adbb7e19c2985218f54f85e))
* **ledger:** readers report Claude usage of each counting version apart ([#1649](https://github.com/intigraph/shantytown/issues/1649)) ([22a9e8d](https://github.com/intigraph/shantytown/commit/22a9e8d3021728a09cfd83106c30fc4c76fd2df6))
* **macos:** tell nested system groups from direct memberships in the job-account check ([#1638](https://github.com/intigraph/shantytown/issues/1638)) ([5976a86](https://github.com/intigraph/shantytown/commit/5976a86810a2c8b34ca176ef2ff1c8f700024498))
* **monitoring:** resolve open blockers when refreshing silent priority work ([#1766](https://github.com/intigraph/shantytown/issues/1766)) ([2a673cb](https://github.com/intigraph/shantytown/commit/2a673cbf56f870f67dbe5134019d505032357cda))
* **names:** keep deployment item ids and org names out of fresh-install text ([#1655](https://github.com/intigraph/shantytown/issues/1655)) ([eb6479e](https://github.com/intigraph/shantytown/commit/eb6479e2a7937812de0ddd132020046ca4598e97))
* **notices:** bundle repeated lead stops without checking item priority ([#1787](https://github.com/intigraph/shantytown/issues/1787)) ([bbeac2f](https://github.com/intigraph/shantytown/commit/bbeac2f3a8b3503efea7538b98df82074323cc21))
* **preflight:** rerun once when only the base moves between candidate reads ([#1664](https://github.com/intigraph/shantytown/issues/1664)) ([659b930](https://github.com/intigraph/shantytown/commit/659b930b0eab679ce73703b188d10d0a9d9e8cf3))
* **provision:** re-check skill link parents at write, name git failures ([#1721](https://github.com/intigraph/shantytown/issues/1721)) ([97bcddd](https://github.com/intigraph/shantytown/commit/97bcddd773c7eae5949bbf381f523cea35e7bc65))
* **provision:** re-provision a job worktree whose skill links are st's own ([#1701](https://github.com/intigraph/shantytown/issues/1701)) ([7e6e311](https://github.com/intigraph/shantytown/commit/7e6e311d5e1e0e0e4a2f3d718e16492ce1423ba2))
* **provision:** skip a job that ends during the walk instead of refusing the run ([#1719](https://github.com/intigraph/shantytown/issues/1719)) ([9da71c2](https://github.com/intigraph/shantytown/commit/9da71c28b778ee8800d03116e282d557a8a36ae0))
* **publication:** keep a PR body the job set when its DONE ending publishes ([#1661](https://github.com/intigraph/shantytown/issues/1661)) ([6332f7a](https://github.com/intigraph/shantytown/commit/6332f7a91dff7a8ec14f419053d1a001c1035aee))
* **publication:** keep job reports out of public pull requests ([#1781](https://github.com/intigraph/shantytown/issues/1781)) ([d0c075e](https://github.com/intigraph/shantytown/commit/d0c075e0dc971b93d54e018aa9eb4e572f426427))
* **publication:** preserve authored pull request descriptions across repairs ([#1779](https://github.com/intigraph/shantytown/issues/1779)) ([9eae3f7](https://github.com/intigraph/shantytown/commit/9eae3f71387bce2b3f293859eff445182737e83c))
* **publish:** replace only st's own summary section in a kept PR body ([#1673](https://github.com/intigraph/shantytown/issues/1673)) ([39cab65](https://github.com/intigraph/shantytown/commit/39cab658297e8e67ef26801ec38b89eef849ff97))
* **queue:** keep a ticket that only waits for a slot, and count an age drop as lost ([#1726](https://github.com/intigraph/shantytown/issues/1726)) ([b725c50](https://github.com/intigraph/shantytown/commit/b725c50bd3e0373e50cc525110154f049ec5f74e))
* **queue:** keep a waiting job when its launch fails for a passing reason ([#1712](https://github.com/intigraph/shantytown/issues/1712)) ([baf9245](https://github.com/intigraph/shantytown/commit/baf9245282b8d9f21b0441eecb5d81e2040e98bb))
* **queue:** start a queued job's deadline when it launches ([#1699](https://github.com/intigraph/shantytown/issues/1699)) ([5d557d4](https://github.com/intigraph/shantytown/commit/5d557d418bdbb13139672b8bbfed0b18a64cbf74))
* **release:** name missing pendant assets before publisher byte checks ([#1776](https://github.com/intigraph/shantytown/issues/1776)) ([11d3443](https://github.com/intigraph/shantytown/commit/11d3443c80d46ec35e9a09507bb95e256646580e))
* **release:** retry incomplete repository pendant downloads when polling ([#1660](https://github.com/intigraph/shantytown/issues/1660)) ([61ccd29](https://github.com/intigraph/shantytown/commit/61ccd297ba861b4226732644ae1045155668fe93))
* **reminders:** acknowledge reopened gates and skip settled unlock ledgers ([#1755](https://github.com/intigraph/shantytown/issues/1755)) ([433b61c](https://github.com/intigraph/shantytown/commit/433b61cfe98a27d35725ddb529849e8dde8b6527))
* **review:** hold the PR when a review requests changes ([#1683](https://github.com/intigraph/shantytown/issues/1683)) ([c032a26](https://github.com/intigraph/shantytown/commit/c032a267acb78b51d866e3a836d50e1a63a5acd4))
* **review:** keep repair comparisons readable after large main merges ([#1754](https://github.com/intigraph/shantytown/issues/1754)) ([ccb9f0a](https://github.com/intigraph/shantytown/commit/ccb9f0adb7f9423c272bcd89c1fec3919bf13df1))
* **review:** post a verdict comment only to the pull request bound at launch ([#1709](https://github.com/intigraph/shantytown/issues/1709)) ([567e9b6](https://github.com/intigraph/shantytown/commit/567e9b61963fd509afedd0df28b068354bc6eb26))
* **review:** preserve notes under follow-ups and identify malformed findings ([#1749](https://github.com/intigraph/shantytown/issues/1749)) ([5303fd0](https://github.com/intigraph/shantytown/commit/5303fd0080927c516e83e2daf425fd42e15d3e54))
* **review:** refuse a second review of the same pull request head ([#1734](https://github.com/intigraph/shantytown/issues/1734)) ([4ac8e18](https://github.com/intigraph/shantytown/commit/4ac8e18afaee8af4bb8c0e89d47357ba6e4936ef))
* **review:** true hold messages and an actor check before releasing a hold ([#1708](https://github.com/intigraph/shantytown/issues/1708)) ([60b3dfb](https://github.com/intigraph/shantytown/commit/60b3dfbfcaf4608af93927a61cc408d09024ff80))
* **seeds:** resolve board blocker aliases and verify dependency deferrals ([#1772](https://github.com/intigraph/shantytown/issues/1772)) ([3658e31](https://github.com/intigraph/shantytown/commit/3658e31e869c39f471c5edfdfa6edb365101b079))
* **spawn:** allow read-only checks on red bases and merged item links ([#1764](https://github.com/intigraph/shantytown/issues/1764)) ([1bc6302](https://github.com/intigraph/shantytown/commit/1bc63024e24d7ef1d23e5a9f861ae2c218896f48))
* **stop-policy:** ask the job pool whether to block a stop ([#1786](https://github.com/intigraph/shantytown/issues/1786)) ([091dbe0](https://github.com/intigraph/shantytown/commit/091dbe06e502213007a7ddb9838221190be0628f))
* **stop-policy:** count a job on any host as work on a ready P0 ([#1669](https://github.com/intigraph/shantytown/issues/1669)) ([b59e90c](https://github.com/intigraph/shantytown/commit/b59e90c4d4918b1d86784445b914097c4ceb92b3))
* **stop-policy:** count the queue before a free slot and a finished job's report as work ([#1688](https://github.com/intigraph/shantytown/issues/1688)) ([2fe0237](https://github.com/intigraph/shantytown/commit/2fe0237367a21c3c07685be4b60d0f555e4f5d71))
* **stop-policy:** name five ready items and block once per state ([#1695](https://github.com/intigraph/shantytown/issues/1695)) ([877e893](https://github.com/intigraph/shantytown/commit/877e893fafee9449541d2919c9faec0d04555eae))
* **stops:** suggest task jobs only for eligible held work ([#1784](https://github.com/intigraph/shantytown/issues/1784)) ([bb591c4](https://github.com/intigraph/shantytown/commit/bb591c4f815346e96918580555cf83e25af392bb))
* **tend:** exclude work with open blockers from stall notices ([#1762](https://github.com/intigraph/shantytown/issues/1762)) ([2ffde9a](https://github.com/intigraph/shantytown/commit/2ffde9ab2066313e0495e5d7bca06ef5250674bc))
* **tend:** give stranded-owner read-backs their own time budget ([#1631](https://github.com/intigraph/shantytown/issues/1631)) ([0fe8f02](https://github.com/intigraph/shantytown/commit/0fe8f02729d9ead70762d24fcab6b72c229f51e2))
* **tend:** name the stage and reason of a failed idle census ([#1662](https://github.com/intigraph/shantytown/issues/1662)) ([19df09d](https://github.com/intigraph/shantytown/commit/19df09d34897f761f65ecf824aba7d2a23a670ac))
* **tend:** read the crew velocity census read-only on a held admission pass ([#1666](https://github.com/intigraph/shantytown/issues/1666)) ([5624e1c](https://github.com/intigraph/shantytown/commit/5624e1cc262547208b07c842dcc3fe0fc7cbe387))
* **tend:** retain the last complete idle count and its source timestamp ([#1619](https://github.com/intigraph/shantytown/issues/1619)) ([951666d](https://github.com/intigraph/shantytown/commit/951666da5254c87e2619c628675a50e0c0d32711))
* **tend:** retire resolved handoffs before stall notices and allow withdrawal ([#1777](https://github.com/intigraph/shantytown/issues/1777)) ([495c9b2](https://github.com/intigraph/shantytown/commit/495c9b2f8d79966eb327d73169cfe9642030f46a))
* **tests:** make the macOS suite meaningful: skip Linux-only tests by facility, fix portable causes ([#1637](https://github.com/intigraph/shantytown/issues/1637)) ([55feedd](https://github.com/intigraph/shantytown/commit/55feedd1a5cc1388085578ab99fa209f5f6e6b5d))
* **triage:** read the footer Claude Code shows while background work runs ([#1753](https://github.com/intigraph/shantytown/issues/1753)) ([6592029](https://github.com/intigraph/shantytown/commit/659202993f34c1a412f00e85af0b74bf6bac48c8))
* **velocity:** do not count a lead's running turn as idle ([#1633](https://github.com/intigraph/shantytown/issues/1633)) ([3df0b39](https://github.com/intigraph/shantytown/commit/3df0b39bfd6eb3fbe8b9c7824195164670196ca2))
* **velocity:** read the ready items again after a proof-budget refusal ([#1693](https://github.com/intigraph/shantytown/issues/1693)) ([642b017](https://github.com/intigraph/shantytown/commit/642b017ee10eee626fcd88e98de233787151845e))


### Performance Improvements

* **history:** do not read unchanged sessions at every turn end ([#1696](https://github.com/intigraph/shantytown/issues/1696)) ([741bb25](https://github.com/intigraph/shantytown/commit/741bb252f5c12c31cc0980541058d73a9d634b6c))
* **inbox:** acknowledge a listed message in one call ([#1760](https://github.com/intigraph/shantytown/issues/1760)) ([fe341df](https://github.com/intigraph/shantytown/commit/fe341dfaa3430967b781f6f29ec60bfa5de3527c))
* **spawn:** give a job its free slot in seconds, not half a minute ([#1741](https://github.com/intigraph/shantytown/issues/1741)) ([703885c](https://github.com/intigraph/shantytown/commit/703885c31a70d2d68e1b3fd8be67ebc8dacad24d))


### Tests

* **cleanup:** wait for the stalled probe before timing the sweep ([#1751](https://github.com/intigraph/shantytown/issues/1751)) ([8ae7c0e](https://github.com/intigraph/shantytown/commit/8ae7c0eb9a69fff0e55af97b70426fbe425336f5))
* **conftest:** run the suite without XDG_RUNTIME_DIR ([#1736](https://github.com/intigraph/shantytown/issues/1736)) ([49fee7e](https://github.com/intigraph/shantytown/commit/49fee7ed79b5dd2d92c44f2cbb7c5a5680186856))
* **deadlines:** isolate subprocess and HTTP checks from scheduler delays ([#1757](https://github.com/intigraph/shantytown/issues/1757)) ([20a280b](https://github.com/intigraph/shantytown/commit/20a280bede8a1d18c5c6ef9c82e71eca7c332b0d))
* **ephemeral:** pin that a worker ticket's track never passes a lead P0 ([#1718](https://github.com/intigraph/shantytown/issues/1718)) ([b94c580](https://github.com/intigraph/shantytown/commit/b94c580235e44e619e5c24b85cd350e9f2a8ebea))
* **ephemeral:** start no real queue drain from the suite ([#1702](https://github.com/intigraph/shantytown/issues/1702)) ([b8a0e09](https://github.com/intigraph/shantytown/commit/b8a0e09bfcbf87218315dead66cdc7fc5d276019))
* fix two macOS intermittents (stat atime compare, selftest timeout) ([#1657](https://github.com/intigraph/shantytown/issues/1657)) ([5269262](https://github.com/intigraph/shantytown/commit/5269262a7ce2de404a26b37ffe5e36e61b0d82ab))
* **memory:** allow slow fixture startup and reaping under load ([#1746](https://github.com/intigraph/shantytown/issues/1746)) ([a51770e](https://github.com/intigraph/shantytown/commit/a51770ecc228f08c279b6d8ffba9767e04bcc340))
* resolve the temp HOME in test_scrub_producer_coverage (macOS /var symlink) ([#1652](https://github.com/intigraph/shantytown/issues/1652)) ([212acfa](https://github.com/intigraph/shantytown/commit/212acfad7d41a0bfc898da6b70293feef6c1b92e))
* **timing:** synchronize readiness and isolate deadline checks ([#1789](https://github.com/intigraph/shantytown/issues/1789)) ([9cbe66e](https://github.com/intigraph/shantytown/commit/9cbe66e6f2e6375e51d532e767cb1c8147af1946))


### Continuous Integration

* **checks:** isolate pull request title edits from the test suite ([#1748](https://github.com/intigraph/shantytown/issues/1748)) ([c4cc61a](https://github.com/intigraph/shantytown/commit/c4cc61a45901d979cd0942bc0acdc1320daaf34b))
* raise the test job limit from 25 to 40 minutes ([#1732](https://github.com/intigraph/shantytown/issues/1732)) ([ee6cf7d](https://github.com/intigraph/shantytown/commit/ee6cf7dcb393448d92389b8194d441642c881bb1))

## [0.65.0](https://github.com/intigraph/shantytown/compare/v0.64.0...v0.65.0) (2026-12-24)


### Features

* **jobs:** operator scripts for a protected macOS job account ([#1602](https://github.com/intigraph/shantytown/issues/1602)) ([8206ddf](https://github.com/intigraph/shantytown/commit/8206ddf47566d3fcdec50f3a011bbbecf5793161))
* **repo:** let the store config name the directories that hold shared checkouts ([#1620](https://github.com/intigraph/shantytown/issues/1620)) ([5bb6a96](https://github.com/intigraph/shantytown/commit/5bb6a96a4930089f5e8a5a452c6980c5f514132a))


### Bug Fixes

* **ci:** take hold-gate merge-group members from the group's own commits ([#1609](https://github.com/intigraph/shantytown/issues/1609)) ([ccf3136](https://github.com/intigraph/shantytown/commit/ccf31369e986a43464800a870277912c8a7c984a))
* **cleanup:** remove validation copies a killed job left behind ([#1617](https://github.com/intigraph/shantytown/issues/1617)) ([ca9d1c1](https://github.com/intigraph/shantytown/commit/ca9d1c1cb851d48dbdc150579553da857e4616f8))
* **drain:** avoid a duplicate review when a completed job awaits gate evidence ([c5e537e](https://github.com/intigraph/shantytown/commit/c5e537e989037b5230e26127398ceef00886c68a))
* **drain:** avoid duplicate review when a completed job awaits gate evidence ([#1623](https://github.com/intigraph/shantytown/issues/1623)) ([c5e537e](https://github.com/intigraph/shantytown/commit/c5e537e989037b5230e26127398ceef00886c68a))
* **drain:** give each refused Forgejo landing one owned decision on the board ([#1624](https://github.com/intigraph/shantytown/issues/1624)) ([63e3255](https://github.com/intigraph/shantytown/commit/63e3255014776e962e99b581e395fc9b84dac749))
* **drain:** keep an auto-merge request through a hold or a settled review ([#1613](https://github.com/intigraph/shantytown/issues/1613)) ([5e37505](https://github.com/intigraph/shantytown/commit/5e37505b3fbf14bb1120c4d76373ac0ebd1066c2))
* **drain:** start one fix job for a merge-queue failure and never re-arm that head ([#1606](https://github.com/intigraph/shantytown/issues/1606)) ([82d8a1b](https://github.com/intigraph/shantytown/commit/82d8a1b48a9fd65c1c882d96bcbc435a754a9c70))
* **ephemeral:** accept Claude Code's one-line paste label as the job's own text ([#1601](https://github.com/intigraph/shantytown/issues/1601)) ([9963f4a](https://github.com/intigraph/shantytown/commit/9963f4a693922aef748d38b0051423dcae638033))
* **ephemeral:** give jobs the exact graph reads they kept guessing ([#1610](https://github.com/intigraph/shantytown/issues/1610)) ([9e6e5a5](https://github.com/intigraph/shantytown/commit/9e6e5a57142800f6bf262bf48abe9d327d2a7923))
* **ephemeral:** judge a composer that is not ours only once it stops changing ([#1603](https://github.com/intigraph/shantytown/issues/1603)) ([7e5cfb7](https://github.com/intigraph/shantytown/commit/7e5cfb7596226b0b22cd7e33dd9e40f4ec516939))
* **ephemeral:** wait out a composer redraw that stands still on a loaded host ([#1612](https://github.com/intigraph/shantytown/issues/1612)) ([21e53c2](https://github.com/intigraph/shantytown/commit/21e53c2f9bafc9d03d6e121c20817b399e12db88))
* **forge:** read every commit status before a Forgejo landing ([#1618](https://github.com/intigraph/shantytown/issues/1618)) ([522e390](https://github.com/intigraph/shantytown/commit/522e390d5c77a37d59c3732712e99c4c64c98d7c))
* **history:** scrub only new transcript records and explain refused relocations ([#1622](https://github.com/intigraph/shantytown/issues/1622)) ([ff95ce1](https://github.com/intigraph/shantytown/commit/ff95ce15bfef0a962f4cef51cfb302779c502fd2))
* **landing:** honor operator merge hold files on Forgejo landings ([#1604](https://github.com/intigraph/shantytown/issues/1604)) ([3f8e096](https://github.com/intigraph/shantytown/commit/3f8e096ad782e525d9d2aa40380aac2a8252b38b))
* **metrics:** keep the ephemeral Codex census complete while live jobs write ([#1608](https://github.com/intigraph/shantytown/issues/1608)) ([8ac4bfa](https://github.com/intigraph/shantytown/commit/8ac4bfa5cee4ca665abd0c4c5485bf7e7403c494))
* **queries:** use configured ontology identities and neutral test fixtures ([#1557](https://github.com/intigraph/shantytown/issues/1557)) ([ab6ea9b](https://github.com/intigraph/shantytown/commit/ab6ea9bcbdd7018f3a2a167fec5650261caf3c09))
* **release:** allow 40 minutes for tests, build and publication ([#1551](https://github.com/intigraph/shantytown/issues/1551)) ([f22477a](https://github.com/intigraph/shantytown/commit/f22477ae7c4ee17ee754db37011eaf4a63402275))
* **spawn:** keep a queued ticket until its launch is final ([#1615](https://github.com/intigraph/shantytown/issues/1615)) ([eb8b992](https://github.com/intigraph/shantytown/commit/eb8b99234c6c3128e5fe89e3debfc7d2db22714c))
* **spawn:** refuse a task item another host already runs as a job ([#1607](https://github.com/intigraph/shantytown/issues/1607)) ([549121e](https://github.com/intigraph/shantytown/commit/549121e488ea049febe2964734ada3c07aee0e25))
* **velocity:** name the step that failed in a partial census ([#1600](https://github.com/intigraph/shantytown/issues/1600)) ([46fbc2f](https://github.com/intigraph/shantytown/commit/46fbc2f832a8bd7b738efb713a26b54abb2eb916))
* **velocity:** reject incomplete dispatch scans and invalid handoff proofs ([#1621](https://github.com/intigraph/shantytown/issues/1621)) ([ecb5d4b](https://github.com/intigraph/shantytown/commit/ecb5d4bff26955f7d85479643219b6f6f48d8e18))

## [0.64.0](https://github.com/intigraph/shantytown/compare/v0.63.0...v0.64.0) (2026-12-24)


### Features

* **admission:** hold new work while host CPU or memory is high ([#1579](https://github.com/intigraph/shantytown/issues/1579)) ([2fd3eab](https://github.com/intigraph/shantytown/commit/2fd3eab0fea55d549c7d2a8d0a0b9b6070f8b624))
* **ephemeral:** release the slot of a job with retained evidence ([#1576](https://github.com/intigraph/shantytown/issues/1576)) ([ea5edf4](https://github.com/intigraph/shantytown/commit/ea5edf4eefe6007a3aa5b40495514f923a337ef4))
* **jobs:** verify memory caps, scope reviews and harden operator settings ([#1569](https://github.com/intigraph/shantytown/issues/1569)) ([479551e](https://github.com/intigraph/shantytown/commit/479551ed207dd3214ff011aee82fb6dfbee10434))
* **spawn:** publish one snapshot of every live and queued job ([#1586](https://github.com/intigraph/shantytown/issues/1586)) ([321dd68](https://github.com/intigraph/shantytown/commit/321dd688faf8dc64096c15576baaeb82a158acd0))


### Bug Fixes

* **cleanup:** read retained workspaces without optional git locks ([#1577](https://github.com/intigraph/shantytown/issues/1577)) ([3871b9a](https://github.com/intigraph/shantytown/commit/3871b9abff7d4a5120eb52caef153f817862c906))
* **ephemeral:** deliver finished haul members when a haul yields ([#1587](https://github.com/intigraph/shantytown/issues/1587)) ([91b9fb4](https://github.com/intigraph/shantytown/commit/91b9fb456792bebd6c940c7381ee59b3f30b2c90))
* **ephemeral:** end the job when st agent stop names one ([#1592](https://github.com/intigraph/shantytown/issues/1592)) ([a02a26d](https://github.com/intigraph/shantytown/commit/a02a26d78347a8b426cb3bad459f0aa24df3a7f4))
* **ephemeral:** keep build-held work from ending as an idle failure ([#1590](https://github.com/intigraph/shantytown/issues/1590)) ([a44b5e4](https://github.com/intigraph/shantytown/commit/a44b5e46843131a6510d77dc1c8ca4e4471b1a38))
* **ephemeral:** put each haul member's lead comments in the prompt ([#1572](https://github.com/intigraph/shantytown/issues/1572)) ([899ed44](https://github.com/intigraph/shantytown/commit/899ed44a224d016274199ba244b4cb31461d1c73))
* **events:** offer a repair once more when it ended without a push ([#1583](https://github.com/intigraph/shantytown/issues/1583)) ([45425b5](https://github.com/intigraph/shantytown/commit/45425b5c357b8c4685e2b3b49ba1203a18a2896f))
* **events:** repair armed PRs that cannot land and admit stale PR events ([#1578](https://github.com/intigraph/shantytown/issues/1578)) ([a36b744](https://github.com/intigraph/shantytown/commit/a36b74458b1460ca839afda7c165c0e21072e50a))
* **hooks:** judge hook silence by the events a hook was due ([#1573](https://github.com/intigraph/shantytown/issues/1573)) ([1f81cfe](https://github.com/intigraph/shantytown/commit/1f81cfe779a3c31be70eb385989c5c4ebc1a8f2b))
* **preflight:** accept work item IDs with several hyphens ([#1574](https://github.com/intigraph/shantytown/issues/1574)) ([3679ed7](https://github.com/intigraph/shantytown/commit/3679ed7c93db478b11ca78a4b01eedaa01965394))
* **reminders:** stop re-reading unchanged stale unlocks every sweep ([#1581](https://github.com/intigraph/shantytown/issues/1581)) ([a9fbca5](https://github.com/intigraph/shantytown/commit/a9fbca53b84a78ee30d80431c9d7b0cf7fc32c40))
* **scrub:** verify each armed hook and reuse a clean sweep ([#1582](https://github.com/intigraph/shantytown/issues/1582)) ([bdbd276](https://github.com/intigraph/shantytown/commit/bdbd2761f5e945cb451c2184384e6e44ed792928))
* **spawn:** keep a launch alive without its client and wake a held queue ([#1596](https://github.com/intigraph/shantytown/issues/1596)) ([a0c7602](https://github.com/intigraph/shantytown/commit/a0c7602a142e331c2df2101dece19ff8ef13cc0e))
* **spawn:** retry a pane that never got its own scope, then requeue ([#1584](https://github.com/intigraph/shantytown/issues/1584)) ([a72f7f0](https://github.com/intigraph/shantytown/commit/a72f7f06f6840ffee031f221f2e841a6100fe811))
* **tend:** stop telling holders to defer asks that defer refuses ([#1597](https://github.com/intigraph/shantytown/issues/1597)) ([6fbdb41](https://github.com/intigraph/shantytown/commit/6fbdb414ddc347ea2d326f4c23cb280e2c09f2ab))
* **velocity:** count crew dispatches in the lead idle clock ([#1594](https://github.com/intigraph/shantytown/issues/1594)) ([3cd39d7](https://github.com/intigraph/shantytown/commit/3cd39d7c2f343f9f49c09b1423640729545fde4b))
* **velocity:** count only proven merges as stale ready work ([#1588](https://github.com/intigraph/shantytown/issues/1588)) ([66476c9](https://github.com/intigraph/shantytown/commit/66476c95d0e68f32647b8a7f3022dd94ac9d7abd))
* **velocity:** keep the census inside its read budget ([#1593](https://github.com/intigraph/shantytown/issues/1593)) ([a0335f8](https://github.com/intigraph/shantytown/commit/a0335f8ad8acadc41482559ecdcb18716573b63f))
* **velocity:** validate job records before linking their PRs ([#1580](https://github.com/intigraph/shantytown/issues/1580)) ([7716eff](https://github.com/intigraph/shantytown/commit/7716effb237750a33354b1706cde61b25830ec51))


### Code Refactoring

* **forge:** let the provider decide which repository aliases apply ([#1589](https://github.com/intigraph/shantytown/issues/1589)) ([82f2539](https://github.com/intigraph/shantytown/commit/82f2539d2537f6e8d604f442a32f07c31d832cff))


### Tests

* **crew:** prove a member's context survives a host and harness change ([#1591](https://github.com/intigraph/shantytown/issues/1591)) ([cebdd4d](https://github.com/intigraph/shantytown/commit/cebdd4d75d02b984e22b6e83755cd88c111ff1fd))
* leave no job temp directory in /tmp, and add a cleanup for old ones ([#1585](https://github.com/intigraph/shantytown/issues/1585)) ([ac35f2e](https://github.com/intigraph/shantytown/commit/ac35f2ee059b2f8634b9cc74913f3489513e0c9b))

## [0.63.0](https://github.com/intigraph/shantytown/compare/v0.62.0...v0.63.0) (2026-12-23)


### Features

* **recruit:** reserve and revalidate grouped ready work ([#1568](https://github.com/intigraph/shantytown/issues/1568)) ([cb272d4](https://github.com/intigraph/shantytown/commit/cb272d42feb905074a2ad7cd2964abaa0ab5467a))


### Bug Fixes

* **velocity:** read each repository from its declared forge ([#1570](https://github.com/intigraph/shantytown/issues/1570)) ([fa890c6](https://github.com/intigraph/shantytown/commit/fa890c679ef6be84e0c33b41ce9965818e97b2d9))

## [0.62.0](https://github.com/intigraph/shantytown/compare/v0.61.0...v0.62.0) (2026-12-23)


### Features

* **ephemeral:** yield between haul members and checkpoint unfinished work ([#1564](https://github.com/intigraph/shantytown/issues/1564)) ([658bddc](https://github.com/intigraph/shantytown/commit/658bddcba4120ab4b53230af4feda932cba6552a))
* **seeds:** route split board reads through a named reader ([#1565](https://github.com/intigraph/shantytown/issues/1565)) ([51eaf54](https://github.com/intigraph/shantytown/commit/51eaf54415eccbd246665e4e9891ae24b0446c5a))

## [0.61.0](https://github.com/intigraph/shantytown/compare/v0.60.3...v0.61.0) (2026-12-23)


### Features

* **decisions:** execute signed choices and record their outcome ([#1544](https://github.com/intigraph/shantytown/issues/1544)) ([454b6f9](https://github.com/intigraph/shantytown/commit/454b6f9c239849ddbd49c53aa46b4f721d5f4346))
* **ephemeral:** run a bound haul as one task job ([#1562](https://github.com/intigraph/shantytown/issues/1562)) ([57d8f24](https://github.com/intigraph/shantytown/commit/57d8f24fe3eff0fc0f33c2c7ba5bbb22f54d274e))
* **fleet:** reclaim idle builds from completed jobs under disk pressure ([#1561](https://github.com/intigraph/shantytown/issues/1561)) ([d9aa351](https://github.com/intigraph/shantytown/commit/d9aa351b480eb147dcca4ddb01121ac0ab1f6eef))
* **quipu:** group ephemeral request metrics by job kind ([#1554](https://github.com/intigraph/shantytown/issues/1554)) ([3627766](https://github.com/intigraph/shantytown/commit/362776626b7892db1748b5fd36adcc4273eb5780))
* **spawn:** bound per-task context budgets by harness ([#1547](https://github.com/intigraph/shantytown/issues/1547)) ([0e52f59](https://github.com/intigraph/shantytown/commit/0e52f59b948d84b64b588c41a170c594faf18969))
* **spawn:** raise Claude auto-compaction windows for per-job budgets ([#1549](https://github.com/intigraph/shantytown/issues/1549)) ([2563eac](https://github.com/intigraph/shantytown/commit/2563eac29ee4050d2158ea11ce965ab075957355))


### Bug Fixes

* **ci:** recognize pinned Forgejo failures beyond the default page ([#1548](https://github.com/intigraph/shantytown/issues/1548)) ([c2393ab](https://github.com/intigraph/shantytown/commit/c2393abd2090d830b2021a0855dfd9cd3a7b2fac))
* **dispatch:** deliver task briefs and enforce read-only task jobs ([#1545](https://github.com/intigraph/shantytown/issues/1545)) ([e8a289e](https://github.com/intigraph/shantytown/commit/e8a289ef8ae2cd73b9e305039efffdc1c56b64c0))
* **ephemeral:** bound launch deadlines and verify terminal evidence before cleanup ([#1550](https://github.com/intigraph/shantytown/issues/1550)) ([4ebf8e1](https://github.com/intigraph/shantytown/commit/4ebf8e143ae0cd49ab80fe628eb38356d4773162))
* **ephemeral:** release usage holds after same-account Codex progress ([#1559](https://github.com/intigraph/shantytown/issues/1559)) ([05e1b9d](https://github.com/intigraph/shantytown/commit/05e1b9dbf7de3922bc6f469138b7633b7eb832fa))
* **ephemeral:** requeue Codex jobs on terminal usage limits ([#1558](https://github.com/intigraph/shantytown/issues/1558)) ([0a265e8](https://github.com/intigraph/shantytown/commit/0a265e834def4c45eed0fdde111bb0fd707fb72a))
* **queue:** prevent stale drains from taking over recovered claims ([#1553](https://github.com/intigraph/shantytown/issues/1553)) ([13da45f](https://github.com/intigraph/shantytown/commit/13da45fbba03a30eb8f2a2d0b29edf9f414576cf))
* **refill:** drop unresolvable reservations and stop repeat idle notices ([#1555](https://github.com/intigraph/shantytown/issues/1555)) ([bdc43dc](https://github.com/intigraph/shantytown/commit/bdc43dc10265d59a3a9eec55df8d256498512c17))
* **spawn:** check Forgejo push permission with job credentials ([#1556](https://github.com/intigraph/shantytown/issues/1556)) ([9cc8372](https://github.com/intigraph/shantytown/commit/9cc8372e6862384dc9090eb00bb98c5d0c582127))
* **stats:** stream weekly job records and separate unattributed calls ([#1552](https://github.com/intigraph/shantytown/issues/1552)) ([af97a9e](https://github.com/intigraph/shantytown/commit/af97a9e759ae2ff836e3079200fd7c49c15ff430))

## [0.60.3](https://github.com/intigraph/shantytown/compare/v0.60.2...v0.60.3) (2026-12-22)


### Bug Fixes

* **inbox:** honor verified turn starts after an idle ceiling check ([#1542](https://github.com/intigraph/shantytown/issues/1542)) ([f0076ba](https://github.com/intigraph/shantytown/commit/f0076ba3fa57a93d21e62f8aec4885d5c1b1cd21))

## [0.60.2](https://github.com/intigraph/shantytown/compare/v0.60.1...v0.60.2) (2026-12-22)


### Bug Fixes

* **inbox:** honor busy delivery evidence before escalating ownership ([#1540](https://github.com/intigraph/shantytown/issues/1540)) ([f608b79](https://github.com/intigraph/shantytown/commit/f608b79afc53a3a027fc0d513eec8346287ca939))

## [0.60.1](https://github.com/intigraph/shantytown/compare/v0.60.0...v0.60.1) (2026-12-22)


### Bug Fixes

* **provision:** project selected manifest skills into private Codex job homes ([#1537](https://github.com/intigraph/shantytown/issues/1537)) ([459c61b](https://github.com/intigraph/shantytown/commit/459c61bfcf958936c2258d198299cda22bd29de0))
* **spawn:** bound broker jobs and signing capabilities by one deadline ([#1536](https://github.com/intigraph/shantytown/issues/1536)) ([f18b044](https://github.com/intigraph/shantytown/commit/f18b0441c916044ee7c3608af797bdbd8602e2d9))

## [0.60.0](https://github.com/intigraph/shantytown/compare/v0.59.2...v0.60.0) (2026-12-21)


### Features

* **dream:** trigger weekly retros from fleet usage ([#1528](https://github.com/intigraph/shantytown/issues/1528)) ([9b792e8](https://github.com/intigraph/shantytown/commit/9b792e89ebae02a6428605022dd7f01dcabb0040))


### Bug Fixes

* **dream:** retry remote podcast handoffs and exclude stopped retro leads ([#1532](https://github.com/intigraph/shantytown/issues/1532)) ([15d0542](https://github.com/intigraph/shantytown/commit/15d0542cf43702aa5726b5a2075f0826c7c0d3aa))
* **inbox:** verify current crew state before escalating ownership ([#1534](https://github.com/intigraph/shantytown/issues/1534)) ([445c631](https://github.com/intigraph/shantytown/commit/445c631dbd5b4591e6d5f2dce56e836ad31e3270))
* **metrics:** report pool availability independently of ranked recruitment ([#1533](https://github.com/intigraph/shantytown/issues/1533)) ([63d1006](https://github.com/intigraph/shantytown/commit/63d1006688bfbe0821e989fca10ec48908ba6c9a))
* **publication:** secure job records and bind verified GitHub repairs to original tasks ([#1529](https://github.com/intigraph/shantytown/issues/1529)) ([e9ced27](https://github.com/intigraph/shantytown/commit/e9ced27715affd9ae8b2b670f039b9e96bfdc996))
* **review:** withdraw queued pull requests when a change request fails ([#1530](https://github.com/intigraph/shantytown/issues/1530)) ([b877602](https://github.com/intigraph/shantytown/commit/b877602e1be998b3fc5013ea08f50ce24890356f))

## [0.59.2](https://github.com/intigraph/shantytown/compare/v0.59.1...v0.59.2) (2026-12-21)


### Bug Fixes

* **recruitment:** scope workflow reads and bound history lookups ([#1526](https://github.com/intigraph/shantytown/issues/1526)) ([46c6c15](https://github.com/intigraph/shantytown/commit/46c6c1590f2991e711617f48a879061c0b3a8d53))

## [0.59.1](https://github.com/intigraph/shantytown/compare/v0.59.0...v0.59.1) (2026-12-21)


### Bug Fixes

* **provision:** reject inconsistent lead mini promotion evidence on retry ([#1523](https://github.com/intigraph/shantytown/issues/1523)) ([09e87a4](https://github.com/intigraph/shantytown/commit/09e87a4efce85d7f5e3d33662ccc2ad0d5a6fa75))

## [0.59.0](https://github.com/intigraph/shantytown/compare/v0.58.0...v0.59.0) (2026-12-21)


### Features

* **telemetry:** expose owner plate read outcomes and consistency alerts ([#1521](https://github.com/intigraph/shantytown/issues/1521)) ([ce3d35c](https://github.com/intigraph/shantytown/commit/ce3d35c5255c7283546a03893fe7bd607ef9c56f))

## [0.58.0](https://github.com/intigraph/shantytown/compare/v0.57.1...v0.58.0) (2026-12-20)


### Features

* **capture:** route restricted checkpoints to local storage ([#1520](https://github.com/intigraph/shantytown/issues/1520)) ([4a8ebe9](https://github.com/intigraph/shantytown/commit/4a8ebe9f48c13868adf9b67389779c760c0edac8))
* **provision:** manage isolated lead minis and verify fenced retirement ([#1516](https://github.com/intigraph/shantytown/issues/1516)) ([fcc86f0](https://github.com/intigraph/shantytown/commit/fcc86f06176f1ca3f483d76d444adf3868dcc02f))


### Bug Fixes

* **provision:** verify promoted lead mini retirement against retained evidence ([#1518](https://github.com/intigraph/shantytown/issues/1518)) ([932133b](https://github.com/intigraph/shantytown/commit/932133b1059ee6886e47be29432fee6f9a92b1dd))
* **refill-reconcile:** bind the reservation lane in the receipt ([#1496](https://github.com/intigraph/shantytown/issues/1496)) ([6f395fd](https://github.com/intigraph/shantytown/commit/6f395fdb6a1a0669e1b61f306201a418620467a0))
* **stats:** reconcile weekly tool calls from one SQLite snapshot ([#1519](https://github.com/intigraph/shantytown/issues/1519)) ([61f1dae](https://github.com/intigraph/shantytown/commit/61f1dae78a90ae4a8e8b03e3e12327feb84ae8ae))

## [0.57.1](https://github.com/intigraph/shantytown/compare/v0.57.0...v0.57.1) (2026-12-20)


### Bug Fixes

* **governor:** reject expired agy quota and verify weekly status ([#1513](https://github.com/intigraph/shantytown/issues/1513)) ([9e8febc](https://github.com/intigraph/shantytown/commit/9e8febc602e6e9a4bc60ac06af8c121b6b784444))
* **retention:** recognize the complete Linux Codex dispatch directory ([#1514](https://github.com/intigraph/shantytown/issues/1514)) ([8822307](https://github.com/intigraph/shantytown/commit/882230756b0e00277cc6e4e3ab8d0ec178e31ced))

## [0.57.0](https://github.com/intigraph/shantytown/compare/v0.56.3...v0.57.0) (2026-12-20)


### Features

* **lifecycle:** record automatic merge execution evidence on scheduled receipts ([#1508](https://github.com/intigraph/shantytown/issues/1508)) ([e4c4610](https://github.com/intigraph/shantytown/commit/e4c46108e9dc838e34fddb7db3641c44bb6ece26))


### Bug Fixes

* **haul:** verify Codex resumes against the current owner plate ([#1511](https://github.com/intigraph/shantytown/issues/1511)) ([3bd7466](https://github.com/intigraph/shantytown/commit/3bd7466d699a882025f556155bfc50ae11ee4cf3))
* **metrics:** count ephemeral Codex homes independently of retirement eligibility ([#1510](https://github.com/intigraph/shantytown/issues/1510)) ([bb55472](https://github.com/intigraph/shantytown/commit/bb55472673c7f5ca403a82e1cd9a4e030a0cb89e))
* **release:** verify the tagged release commit on later main pushes ([#1504](https://github.com/intigraph/shantytown/issues/1504)) ([9f6a23e](https://github.com/intigraph/shantytown/commit/9f6a23ec9f52b259f375c802082fedc4e22a3ea8))
* **reminders:** route Seeds lapses when the overdue read fails ([#1472](https://github.com/intigraph/shantytown/issues/1472)) ([8680928](https://github.com/intigraph/shantytown/commit/8680928ce9ea69fcc581575c46bd31b7914e55cf))
* **review:** keep private report details out of public verdicts ([#1505](https://github.com/intigraph/shantytown/issues/1505)) ([b30a5b6](https://github.com/intigraph/shantytown/commit/b30a5b680438cc8a895771c1afa550ef915fee6b))
* **seeds:** retain review and acceptance waits in owner reads ([#1507](https://github.com/intigraph/shantytown/issues/1507)) ([6c03f93](https://github.com/intigraph/shantytown/commit/6c03f93e28acf741089fe8dd9082400dabc50e88))
* **stop:** retire queued routine PR results before blocking leads ([#1502](https://github.com/intigraph/shantytown/issues/1502)) ([d47cb2b](https://github.com/intigraph/shantytown/commit/d47cb2b311f884bf5934856223bd130fbf66987a))
* **tend:** bound native inbox reads during delivery supervision ([#1509](https://github.com/intigraph/shantytown/issues/1509)) ([14e079d](https://github.com/intigraph/shantytown/commit/14e079db10441fa88ab12bf01ce68dfe7bc5aed9))
* **tend:** observe idle work while launch admission is busy ([#1506](https://github.com/intigraph/shantytown/issues/1506)) ([e10ecd2](https://github.com/intigraph/shantytown/commit/e10ecd2620a74be1c84cd21b3d9638aef507393c))

## [0.56.3](https://github.com/intigraph/shantytown/compare/v0.56.2...v0.56.3) (2026-12-19)


### Bug Fixes

* **cycle:** record deliberate stops against the served request ([5c7868b](https://github.com/intigraph/shantytown/commit/5c7868bc454eaf5ae2fac2881d5525afaf480b0e))
* **cycle:** withdraw the served request after a deliberate stop ([#1500](https://github.com/intigraph/shantytown/issues/1500)) ([5c7868b](https://github.com/intigraph/shantytown/commit/5c7868bc454eaf5ae2fac2881d5525afaf480b0e))
* **drain:** isolate incomplete verdicts and triage confirmed Forgejo merge refusals ([#1497](https://github.com/intigraph/shantytown/issues/1497)) ([f0e6b32](https://github.com/intigraph/shantytown/commit/f0e6b32e56263711b58c95ce313158741ccff587))
* **ephemeral:** turn the pool drain recruiter off by default ([#1495](https://github.com/intigraph/shantytown/issues/1495)) ([19dc257](https://github.com/intigraph/shantytown/commit/19dc25782fd48cd736302691355c250a860b1bfd))
* **events:** record refused landings and fix rounds on the controller path ([#1462](https://github.com/intigraph/shantytown/issues/1462)) ([e8cf700](https://github.com/intigraph/shantytown/commit/e8cf700dcea83ecc7f8640b1a50d24594f14caae))
* **inbox:** respect the 50-message native page limit for listings and counts ([#1499](https://github.com/intigraph/shantytown/issues/1499)) ([9b69cb8](https://github.com/intigraph/shantytown/commit/9b69cb8d563953e4ca6d500fe80aa6f34484f559))
* **lifecycle:** rotate budgeted PR admission and reconcile exact-head landing ([#1491](https://github.com/intigraph/shantytown/issues/1491)) ([78a09f8](https://github.com/intigraph/shantytown/commit/78a09f84591174baaea549903dda30e4e2c96485))
* **serial-landing:** read large Quipu metrics and honour review mode none ([#1488](https://github.com/intigraph/shantytown/issues/1488)) ([37993ab](https://github.com/intigraph/shantytown/commit/37993abbb4ccaebdd5d163dacb8a4f39eb69473b))
* **spawn:** refuse a task job on a PR the last report called done at the same head ([#1489](https://github.com/intigraph/shantytown/issues/1489)) ([46c5716](https://github.com/intigraph/shantytown/commit/46c5716c59065656436c6fc61102248072451acd))
* **tend:** reconcile Codex starts and publish current idle-ready coverage ([#1498](https://github.com/intigraph/shantytown/issues/1498)) ([d49f407](https://github.com/intigraph/shantytown/commit/d49f4075ab03bfec9fe2246d92d1ec6704e5a2fb))
* **tend:** skip stall board reads without roster candidates ([#1501](https://github.com/intigraph/shantytown/issues/1501)) ([58a91a2](https://github.com/intigraph/shantytown/commit/58a91a22cc31cf2f455202254358afed5169935d))


### Documentation

* **crew-lanes:** name the configured ontology namespace ([#1490](https://github.com/intigraph/shantytown/issues/1490)) ([3995812](https://github.com/intigraph/shantytown/commit/3995812b8dfc073cea842d4fc58f3d27a087f7b7))
* **crew-lanes:** name the configured ontology namespace, not one deployment's ([3995812](https://github.com/intigraph/shantytown/commit/3995812b8dfc073cea842d4fc58f3d27a087f7b7))
* **refill:** state the laned-reservation refusal in uncertain-delivery reconciliation ([#1492](https://github.com/intigraph/shantytown/issues/1492)) ([2b80bfe](https://github.com/intigraph/shantytown/commit/2b80bfe1658d01e05a9072ee43e179cc0caf1187))


### Tests

* **rank:** pin the rank guide's dry-run samples to the parser and snapshot ([#1494](https://github.com/intigraph/shantytown/issues/1494)) ([0dd123a](https://github.com/intigraph/shantytown/commit/0dd123a5df08be711d687c47752f2133409f4632))

## [0.56.2](https://github.com/intigraph/shantytown/compare/v0.56.1...v0.56.2) (2026-12-19)


### Bug Fixes

* **ephemeral:** keep declared PR metadata before the PR exists and build receipts from known keys ([#1486](https://github.com/intigraph/shantytown/issues/1486)) ([f9bd1e6](https://github.com/intigraph/shantytown/commit/f9bd1e609e98be7c3de7aeb7ec8ea7d2a96a2c91))
* **publish:** open the PR with the job's declared title and admit corrected receipts ([f9bd1e6](https://github.com/intigraph/shantytown/commit/f9bd1e609e98be7c3de7aeb7ec8ea7d2a96a2c91))

## [0.56.1](https://github.com/intigraph/shantytown/compare/v0.56.0...v0.56.1) (2026-12-19)


### Bug Fixes

* **blocked:** count active Seeds gates as blockers in tend alarms and item show ([#1483](https://github.com/intigraph/shantytown/issues/1483)) ([514beed](https://github.com/intigraph/shantytown/commit/514beed84352ed77b5ff484f8f27e3f479239b70))
* **inbox:** serve st inbox from the bounded sd msg inbox page ([#1484](https://github.com/intigraph/shantytown/issues/1484)) ([9c4a532](https://github.com/intigraph/shantytown/commit/9c4a532acefe7638ab12295af5dfca76c992e731))
* **serial-landing:** identify failed reads in drain skip messages ([#1481](https://github.com/intigraph/shantytown/issues/1481)) ([2cbc67a](https://github.com/intigraph/shantytown/commit/2cbc67a0016da39fa43e55e9db4ba821f3f4dc77))
* **spawn:** preserve identity checks before pinned retry reads ([#1482](https://github.com/intigraph/shantytown/issues/1482)) ([86c3f23](https://github.com/intigraph/shantytown/commit/86c3f23608d0f654ce0b305cea5f786b572d7bfa))

## [0.56.0](https://github.com/intigraph/shantytown/compare/v0.55.0...v0.56.0) (2026-12-19)


### Features

* **capture:** route restricted operator messages to the private spool ([#1476](https://github.com/intigraph/shantytown/issues/1476)) ([685196d](https://github.com/intigraph/shantytown/commit/685196d7a6f8547036d8b6e26f7c178dddf3bc24))
* **ci-red:** add an offline acceptance check for owner notice latency ([#1465](https://github.com/intigraph/shantytown/issues/1465)) ([d13e7db](https://github.com/intigraph/shantytown/commit/d13e7dbbb4d0e14002d15e5c455f419300d636e9))
* **pr-events:** admit stale-draft finishers and publish draft_jobs snapshots ([#1480](https://github.com/intigraph/shantytown/issues/1480)) ([2598dff](https://github.com/intigraph/shantytown/commit/2598dff7eaeeb1e3d5b90e80084f3536235c0332))
* **stats:** weekly stack tool outcomes joined to the job ledger ([#1461](https://github.com/intigraph/shantytown/issues/1461)) ([0308572](https://github.com/intigraph/shantytown/commit/0308572f23f758972f6498ab482260273c0565a9))
* **tend:** emit the crew velocity census and fence stale-ready closure ([#1463](https://github.com/intigraph/shantytown/issues/1463)) ([09c48d4](https://github.com/intigraph/shantytown/commit/09c48d4b8c556f1cc11da4d312f46f2e20ebc434))
* **velocity:** exact children read, fenced closure ports and inline comments ([#1466](https://github.com/intigraph/shantytown/issues/1466)) ([62aa6b9](https://github.com/intigraph/shantytown/commit/62aa6b958199a89a5b4c16768a9d742a6526223e))


### Bug Fixes

* **auto-merge:** preserve verified queue admission across drain passes ([#1468](https://github.com/intigraph/shantytown/issues/1468)) ([72311d7](https://github.com/intigraph/shantytown/commit/72311d769c6a12b20bf400be97f63788e73c9f06))
* **cleanup:** check ignored instructions and handle empty kit receipts ([#1470](https://github.com/intigraph/shantytown/issues/1470)) ([4ae36a2](https://github.com/intigraph/shantytown/commit/4ae36a2ae278dab32ba413345e8532a360498c8b))
* **handoffs:** bind scoped apply notices to one item ([#1467](https://github.com/intigraph/shantytown/issues/1467)) ([de02d41](https://github.com/intigraph/shantytown/commit/de02d41907f5b27d1ae4fe62e1438e278df5450b))
* **publication:** distinguish repository read failures from unreadable visibility ([#1469](https://github.com/intigraph/shantytown/issues/1469)) ([3ece82c](https://github.com/intigraph/shantytown/commit/3ece82c6943b2dc9d430445d593e6af4fc27f8e5))
* **quiet-time:** settle notices to ephemeral jobs instead of deferring them forever ([#1478](https://github.com/intigraph/shantytown/issues/1478)) ([fb482a3](https://github.com/intigraph/shantytown/commit/fb482a3d703796304fcb36a04559c15a0d309760))
* **ranking:** keep directive boosts within priority bands in Now and Next ([#1475](https://github.com/intigraph/shantytown/issues/1475)) ([cdefcd8](https://github.com/intigraph/shantytown/commit/cdefcd8967de65547bf6f0ed0d4b84586f707858))
* **recruit:** reject icebox blockers during chase revalidation ([#1460](https://github.com/intigraph/shantytown/issues/1460)) ([955d27c](https://github.com/intigraph/shantytown/commit/955d27c0408932833714c4acd36432a4b0711f4a))
* **spawn:** keep override reasons on requeue and bind the pushed head in receipts ([#1479](https://github.com/intigraph/shantytown/issues/1479)) ([1398e5b](https://github.com/intigraph/shantytown/commit/1398e5bf9ded8b3d4b0341a38eff056d683cfa46))
* **spawn:** scope the early pane check to task jobs ([#1464](https://github.com/intigraph/shantytown/issues/1464)) ([d0c4f7d](https://github.com/intigraph/shantytown/commit/d0c4f7d6b07629b2dd3620c85c8425d7bd3c323b))
* **storage:** start pressure cleanup before the free space reserve is breached ([#1455](https://github.com/intigraph/shantytown/issues/1455)) ([38d5f7d](https://github.com/intigraph/shantytown/commit/38d5f7d0e819ec8c48716675bbc40f838089b54a))
* **tend:** send due seed batches and ranking reminders together ([#1471](https://github.com/intigraph/shantytown/issues/1471)) ([91d9aa7](https://github.com/intigraph/shantytown/commit/91d9aa7394c4f7be13720a90035e007131ce433b))
* **velocity:** guard stale closure with exact closed children and scope evidence ([#1474](https://github.com/intigraph/shantytown/issues/1474)) ([b8e685c](https://github.com/intigraph/shantytown/commit/b8e685cb71f44cd52f5dbe39aa7bcc834424529d))


### Performance Improvements

* **plate:** share subject bindings across owner field projections ([#1477](https://github.com/intigraph/shantytown/issues/1477)) ([63f8dbc](https://github.com/intigraph/shantytown/commit/63f8dbc3c1ea0dcc86002bf7d8abf5fa249dcb17))


### Tests

* **job-runs:** export a job run and pass the real shuttle verify ([#1473](https://github.com/intigraph/shantytown/issues/1473)) ([b4c6584](https://github.com/intigraph/shantytown/commit/b4c658404e66463b750782187b641bc2e74ae42e))

## [0.55.0](https://github.com/intigraph/shantytown/compare/v0.54.1...v0.55.0) (2026-12-18)


### Features

* **events:** notify the owning lead once for verified PR review churn ([#1457](https://github.com/intigraph/shantytown/issues/1457)) ([e3a4d28](https://github.com/intigraph/shantytown/commit/e3a4d28578c4b57c802f3d18a1ddb2829b47f831))

## [0.54.1](https://github.com/intigraph/shantytown/compare/v0.54.0...v0.54.1) (2026-12-18)


### Bug Fixes

* **pr-events:** validate Forgejo producer IDs and retain ledger keys ([#1452](https://github.com/intigraph/shantytown/issues/1452)) ([10dbac0](https://github.com/intigraph/shantytown/commit/10dbac0b5eadadabaf4822cc3f3e9478becdae63))
* **publication:** never un-draft a parked PR on publish ([#1456](https://github.com/intigraph/shantytown/issues/1456)) ([4f52df2](https://github.com/intigraph/shantytown/commit/4f52df2cc1a433f2aa9b527592492c42c93e2438))
* **tend:** batch blocked-item scans and dependency reads on native Seeds ([#1454](https://github.com/intigraph/shantytown/issues/1454)) ([fbe157a](https://github.com/intigraph/shantytown/commit/fbe157a0843cb34d9d29987f4b78020958c61893))

## [0.54.0](https://github.com/intigraph/shantytown/compare/v0.53.0...v0.54.0) (2026-12-18)


### Features

* **ephemeral:** explain apply UID readiness and verify dry-run isolation ([#1451](https://github.com/intigraph/shantytown/issues/1451)) ([75418b1](https://github.com/intigraph/shantytown/commit/75418b18f7ded993fda40f3c0698b884a2aed40e))


### Bug Fixes

* **cleanup:** refuse instead of raising on a looping log path ([#1450](https://github.com/intigraph/shantytown/issues/1450)) ([e2efc81](https://github.com/intigraph/shantytown/commit/e2efc81fa6393f808eb47e0110cbd8d0406f449b))
* **review:** honor internal no-review policy when authorship is missing ([#1448](https://github.com/intigraph/shantytown/issues/1448)) ([ecb2129](https://github.com/intigraph/shantytown/commit/ecb21297125cc35685b77253c5db4cea22f01723))
* **spawn:** bind a task job only to a PR that belongs to its item ([#1449](https://github.com/intigraph/shantytown/issues/1449)) ([5519c16](https://github.com/intigraph/shantytown/commit/5519c162ddcf97f340ffd2d17ecf9ae646ef4974))
* **spawn:** retain the dispatching lead’s latest Context in task prompts ([#1447](https://github.com/intigraph/shantytown/issues/1447)) ([2042c28](https://github.com/intigraph/shantytown/commit/2042c28e40ec11cdae42a4b414f32038c2e79495))
* **triage:** replay archived alert jobs and release stuck alert intents ([#1445](https://github.com/intigraph/shantytown/issues/1445)) ([8f21561](https://github.com/intigraph/shantytown/commit/8f2156156749b726d5f417b156c1528cf1a933f2))

## [0.53.0](https://github.com/intigraph/shantytown/compare/v0.52.3...v0.53.0) (2026-12-18)


### Features

* **cleanup:** preview reclamation before lifecycle removal ([#1178](https://github.com/intigraph/shantytown/issues/1178)) ([60521ad](https://github.com/intigraph/shantytown/commit/60521ade339df5fcc4eccb2d74d1f0bab7385b04))
* **stop-policy:** prompt the administrator when a directive is not followed ([#1274](https://github.com/intigraph/shantytown/issues/1274)) ([16769e9](https://github.com/intigraph/shantytown/commit/16769e96ded70959e206e738ba5c692145babb9f))


### Bug Fixes

* **crew-lanes:** keep --dry-run stdout pure Turtle ([#1325](https://github.com/intigraph/shantytown/issues/1325)) ([e3b7035](https://github.com/intigraph/shantytown/commit/e3b7035b9383d88180deac516765560d405d01a4))
* **ephemeral:** hold a requeued launch's name until its worktree and branch are gone ([#1389](https://github.com/intigraph/shantytown/issues/1389)) ([536293d](https://github.com/intigraph/shantytown/commit/536293d54a040b8e848f95c21fe8f91a6f407af0))
* **job-context:** treat duplicate comment ids as incomplete ([#1443](https://github.com/intigraph/shantytown/issues/1443)) ([158ddad](https://github.com/intigraph/shantytown/commit/158ddad638ba2ccb7e418cdfc21287d3ae72d8de))
* **session:** carry the Quipu endpoint and surface Bobbin pins on crew startup ([#1301](https://github.com/intigraph/shantytown/issues/1301)) ([0a4cfd8](https://github.com/intigraph/shantytown/commit/0a4cfd81bdc3c4098cb8d8ee660ae54c79e09e31))
* **spawn:** verify shared launch snapshots and batched item proofs ([#1396](https://github.com/intigraph/shantytown/issues/1396)) ([e91b78e](https://github.com/intigraph/shantytown/commit/e91b78ef5075b4d1457b16ed0e05f08568148729))


### Code Refactoring

* **triage:** keep alert checks around the shared evidence writer ([#1260](https://github.com/intigraph/shantytown/issues/1260)) ([97a9d4a](https://github.com/intigraph/shantytown/commit/97a9d4a7699044b094cac0e6f8a0349a24be46a3))


### Continuous Integration

* check hold labels on pull requests and merge groups ([#1337](https://github.com/intigraph/shantytown/issues/1337)) ([d6ac542](https://github.com/intigraph/shantytown/commit/d6ac542cc6b375e356eef9809e0cae09798e340a))

## [0.52.3](https://github.com/intigraph/shantytown/compare/v0.52.2...v0.52.3) (2026-12-17)


### Bug Fixes

* **directive-rank:** give the directive-links read a 5s deadline ([#1440](https://github.com/intigraph/shantytown/issues/1440)) ([351823e](https://github.com/intigraph/shantytown/commit/351823e1826ae45513d746c0f8715d6f71ba7d6a))

## [0.52.2](https://github.com/intigraph/shantytown/compare/v0.52.1...v0.52.2) (2026-12-17)


### Bug Fixes

* **gate-verdict:** single-flight /verdict/verify per host ([#1438](https://github.com/intigraph/shantytown/issues/1438)) ([9dce2ab](https://github.com/intigraph/shantytown/commit/9dce2ab208a1cd14b12cf6a60d7a8279425f8505))

## [0.52.1](https://github.com/intigraph/shantytown/compare/v0.52.0...v0.52.1) (2026-12-17)


### Bug Fixes

* **publish:** title job PRs by their most significant commit and keep existing titles ([#1435](https://github.com/intigraph/shantytown/issues/1435)) ([0a125a1](https://github.com/intigraph/shantytown/commit/0a125a14f1a3571d2a7c9a05342c423b2b509698))

## [0.52.0](https://github.com/intigraph/shantytown/compare/v0.51.2...v0.52.0) (2026-12-17)


### ⚠ BREAKING CHANGES

* **operator:** an earlier Quechua namespace is read only when [operator] vocabulary_aliases lists it. Without the alias, blocker edges stored under it stop holding work back. `st ops doctor` now reads which blockedOn spellings the tracker graphs hold and exits 1 on any that no reader covers, so that state cannot pass silently.

### Features

* **operator:** accept handle aliases for one operator ([#1425](https://github.com/intigraph/shantytown/issues/1425)) ([af920c2](https://github.com/intigraph/shantytown/commit/af920c22a569e46b0e20e870341be38368ed32a8))
* **roster:** schedule bounded delivery only for pending changes ([#1417](https://github.com/intigraph/shantytown/issues/1417)) ([a6a04b7](https://github.com/intigraph/shantytown/commit/a6a04b7e31403844986c3f84173a7347d4d8e57a))
* **spawn:** refuse a task job on an item a job already found landed ([#1399](https://github.com/intigraph/shantytown/issues/1399)) ([3b0f617](https://github.com/intigraph/shantytown/commit/3b0f617a557ab425513ca2244ebb7c431f0fb2a7))


### Bug Fixes

* **census:** name the first reason an item census is incomplete ([#1421](https://github.com/intigraph/shantytown/issues/1421)) ([bfe211e](https://github.com/intigraph/shantytown/commit/bfe211e71d0171868d9d61e9360eacde931d0d33))
* **ci-red:** key the item-less digest by a repo digest ([#1420](https://github.com/intigraph/shantytown/issues/1420)) ([2b86dbd](https://github.com/intigraph/shantytown/commit/2b86dbd6ddb4f65f178adbf83f7bd52341490c9e))
* **cleanup:** preserve workspace ownership and move probes off governor publication ([#1430](https://github.com/intigraph/shantytown/issues/1430)) ([a6d3ad3](https://github.com/intigraph/shantytown/commit/a6d3ad35b335aab304407b8980a9acf6cd399a0c))
* **cleanup:** reap ended trees that carry projected kit links ([#1395](https://github.com/intigraph/shantytown/issues/1395)) ([c7d364c](https://github.com/intigraph/shantytown/commit/c7d364c54c048906f7456530f151e598bc01c48a))
* **defer:** keep active work out of ready while installing external gates ([#1428](https://github.com/intigraph/shantytown/issues/1428)) ([ddd4136](https://github.com/intigraph/shantytown/commit/ddd413633d2032aed83c3e22c4da4842e2136914))
* **ephemeral:** cap change-request rounds and record refusal causes ([#1398](https://github.com/intigraph/shantytown/issues/1398)) ([01312b7](https://github.com/intigraph/shantytown/commit/01312b73591dff071fe848a770e5fdc3c27d5fa9))
* **ephemeral:** load review history for merge events before dispatch ([#1414](https://github.com/intigraph/shantytown/issues/1414)) ([6e16692](https://github.com/intigraph/shantytown/commit/6e16692cbc20f7fc5f0957f59bb7dd870401b185))
* **gate-verdict:** read the supersession switch from the environment only ([#1426](https://github.com/intigraph/shantytown/issues/1426)) ([75215fb](https://github.com/intigraph/shantytown/commit/75215fb8a043ac033d34b76ff38a18a3e42531d3))
* **haul:** hold items per ledger record and judge each once per stop ([#1427](https://github.com/intigraph/shantytown/issues/1427)) ([11cbc91](https://github.com/intigraph/shantytown/commit/11cbc91aec27e12ccbdf33db1266f17e81d2c21f))
* **inbox:** retry a bounded count once after a concurrent write ([#1401](https://github.com/intigraph/shantytown/issues/1401)) ([080a9ff](https://github.com/intigraph/shantytown/commit/080a9ff8246c2d6df0c07abb0a8e81b7b8e3711c))
* **landing:** verify pending arms and retire superseded approvals ([#1415](https://github.com/intigraph/shantytown/issues/1415)) ([1813ff4](https://github.com/intigraph/shantytown/commit/1813ff4befc8cf2cf821434ce7531b91955716d2))
* **operator:** preserve ASK detection, ranking roots and classifier protection ([#1413](https://github.com/intigraph/shantytown/issues/1413)) ([bbcae6d](https://github.com/intigraph/shantytown/commit/bbcae6ddef0e1939bedca4b4512b187ac44be3f8))
* **overdue:** confirm a known reminder receipt with one point read ([#1406](https://github.com/intigraph/shantytown/issues/1406)) ([958d113](https://github.com/intigraph/shantytown/commit/958d1138a676729fa3e44c9ca84a3e462f0d8247))
* **panemem:** wait past a logind session scope before bounding a pane ([#1416](https://github.com/intigraph/shantytown/issues/1416)) ([a848b2f](https://github.com/intigraph/shantytown/commit/a848b2f7139a8a43b0c058a7944f3ac90ffb871d))
* **publication:** bound authorship warnings and omit private error text ([#1409](https://github.com/intigraph/shantytown/issues/1409)) ([67de64f](https://github.com/intigraph/shantytown/commit/67de64fd9a304ae02b88c5f7863ef0f5362d7676))
* **publication:** judge a merge commit by its own additions ([#1408](https://github.com/intigraph/shantytown/issues/1408)) ([bd74df2](https://github.com/intigraph/shantytown/commit/bd74df2f008209334226be49ead5451f6ca7b868))
* **publication:** record Forgejo PR authorship without a node ID ([#1411](https://github.com/intigraph/shantytown/issues/1411)) ([7b5adb2](https://github.com/intigraph/shantytown/commit/7b5adb20818dfb0a2f0bf1fec6a2e64d2351a721))
* **quiet-time:** record why a transition notice is deferred and how long ([#1418](https://github.com/intigraph/shantytown/issues/1418)) ([6183256](https://github.com/intigraph/shantytown/commit/6183256401a8385a936f5406925b3aacbd07252e))
* **ranking:** exclude closed leaves from directive ancestry reads ([#1419](https://github.com/intigraph/shantytown/issues/1419)) ([d878675](https://github.com/intigraph/shantytown/commit/d87867512dbd9cb47f54507976ced1ed716542ee))
* **recruit:** count native-blocked rows as blocked in the skip tally ([#1424](https://github.com/intigraph/shantytown/issues/1424)) ([d26dca0](https://github.com/intigraph/shantytown/commit/d26dca0d65436c0155d4ec748d97efaf9878de27))
* **recruit:** resolve each repo's forge as launch does; stop asking for hand spawns ([#1405](https://github.com/intigraph/shantytown/issues/1405)) ([d270f1f](https://github.com/intigraph/shantytown/commit/d270f1f6513aab11caff37e265f56c4a17997b53))
* **release:** keep breaking changes on minor versions before 1.0 ([#1431](https://github.com/intigraph/shantytown/issues/1431)) ([333d84a](https://github.com/intigraph/shantytown/commit/333d84abf333b463bd49e9b00dbb3f9eeff46311))
* **review:** key Forgejo verdict records by the authorship PR node ([#1422](https://github.com/intigraph/shantytown/issues/1422)) ([76be974](https://github.com/intigraph/shantytown/commit/76be97438aae7559f05e23e0a5920ec2d2835412))
* **review:** make a change request binding and keep task jobs from arming ([#1404](https://github.com/intigraph/shantytown/issues/1404)) ([980a896](https://github.com/intigraph/shantytown/commit/980a896a1c756fefe248c70ad09da75aa532d471))
* **review:** treat cancelled runs superseded on the same head as non-blocking ([#1433](https://github.com/intigraph/shantytown/issues/1433)) ([a3e1d05](https://github.com/intigraph/shantytown/commit/a3e1d05f3c0cdbec666549719ca592e87b06751f))
* **roster:** fence local mutations and require reconciliation after interruption ([#1432](https://github.com/intigraph/shantytown/issues/1432)) ([c2cda41](https://github.com/intigraph/shantytown/commit/c2cda41e2e9f6990397ba6f0d71c5c1f8f88053d))
* **seeds:** check board format in the work item display query ([#1392](https://github.com/intigraph/shantytown/issues/1392)) ([564712a](https://github.com/intigraph/shantytown/commit/564712ac5214442864cad04ff11a0c19c333336e))
* **spawn:** preserve review dedup and retry prior notices before new tasks ([#1412](https://github.com/intigraph/shantytown/issues/1412)) ([4d3992c](https://github.com/intigraph/shantytown/commit/4d3992c5cf11e9593af9ae82e9f3a75947d0ab3f))
* **stop-failure:** clear safeguard holds with a receipt and page the operator ([#1394](https://github.com/intigraph/shantytown/issues/1394)) ([d8d7f7c](https://github.com/intigraph/shantytown/commit/d8d7f7ca995c26618127a3f45e540d47ca783f99))
* **tend:** check the exact stall receipt without listing inbox windows ([#1402](https://github.com/intigraph/shantytown/issues/1402)) ([5c66672](https://github.com/intigraph/shantytown/commit/5c666727cd96efb7cb92fc418268996a66a660ba))
* **triage:** read a footerless Codex composer above its warning row ([#1410](https://github.com/intigraph/shantytown/issues/1410)) ([1618ede](https://github.com/intigraph/shantytown/commit/1618edeebb7c40b433e2331269dfd198a449bb23))


### Tests

* **apply:** reject mismatched socket peers and preserve mailbox results ([#1429](https://github.com/intigraph/shantytown/issues/1429)) ([29c0ef4](https://github.com/intigraph/shantytown/commit/29c0ef4d60c58f0686cef64e4508be7d8c04e0d0))
* **checkpoint:** assert an unfinished ending's item comment names the pushed branch ([0a29c82](https://github.com/intigraph/shantytown/commit/0a29c8230f42e6b76a927e97d4b019310dc08b24))
* **checkpoint:** verify unfinished jobs deliver the checkpoint to both recipients ([#1363](https://github.com/intigraph/shantytown/issues/1363)) ([0a29c82](https://github.com/intigraph/shantytown/commit/0a29c8230f42e6b76a927e97d4b019310dc08b24))
* **codex:** verify launch lock contention and standalone release ownership ([#1403](https://github.com/intigraph/shantytown/issues/1403)) ([12788f8](https://github.com/intigraph/shantytown/commit/12788f8a6c5e7c0dbf0aad2cb39c3daadfefdac0))
* **ephemeral:** verify idle timeout without a prompt reader ([#1397](https://github.com/intigraph/shantytown/issues/1397)) ([d328c1d](https://github.com/intigraph/shantytown/commit/d328c1de64699e75a22aac4843ed7205d4406bf9))
* **job-profiles:** emit the Forgejo-only ci-green merge reason as Forgejo ([#1423](https://github.com/intigraph/shantytown/issues/1423)) ([ccc4991](https://github.com/intigraph/shantytown/commit/ccc4991ee7ba1c95669caaf0efe2687afa34980c))
* **mini:** verify retained Seeds proposals with native tools ([#1400](https://github.com/intigraph/shantytown/issues/1400)) ([65498ff](https://github.com/intigraph/shantytown/commit/65498ffad3ba9834762fbfecfaad43932dc6775c))
* **spawn:** exercise task approval reads on both forges ([#1407](https://github.com/intigraph/shantytown/issues/1407)) ([c85ec0b](https://github.com/intigraph/shantytown/commit/c85ec0b5ee177a05a6b51dc00f9606a9163ff984))

## [0.51.2](https://github.com/intigraph/shantytown/compare/v0.51.1...v0.51.2) (2026-12-16)


### Bug Fixes

* **spawn:** preserve one CI red notice per head after admission ([#1379](https://github.com/intigraph/shantytown/issues/1379)) ([8914b39](https://github.com/intigraph/shantytown/commit/8914b397838a406bd3488770ac980e6f68752bba))
* **spawn:** skip names with a Codex home and keep tickets on a name collision ([#1388](https://github.com/intigraph/shantytown/issues/1388)) ([88a1138](https://github.com/intigraph/shantytown/commit/88a1138b8e1be05720b1a5e27defad10d689c501))


### Tests

* **checkpoint:** supply the harness for terminal evidence delivery ([#1358](https://github.com/intigraph/shantytown/issues/1358)) ([f5583d2](https://github.com/intigraph/shantytown/commit/f5583d214c7e4184d08bab0db494de4d3203d84a))
* **ephemeral:** verify live spawn balancing and clarify harness help ([#1387](https://github.com/intigraph/shantytown/issues/1387)) ([641775c](https://github.com/intigraph/shantytown/commit/641775c62783cb7cc3a20e929819c2bbf1ca2fc1))
* **review:** a review spawned with enqueue off now pins its head and arms ([#1390](https://github.com/intigraph/shantytown/issues/1390)) ([47c3ae2](https://github.com/intigraph/shantytown/commit/47c3ae206349a5e34503b4539384196c4e1e2d2b))

## [0.51.1](https://github.com/intigraph/shantytown/compare/v0.51.0...v0.51.1) (2026-12-15)


### Bug Fixes

* **capture:** write a tracked work item as a full IRI so a dotted seed ID flushes ([#1385](https://github.com/intigraph/shantytown/issues/1385)) ([f614613](https://github.com/intigraph/shantytown/commit/f6146138ae3e6749416569ee977fabccd2d5493d))

## [0.51.0](https://github.com/intigraph/shantytown/compare/v0.50.0...v0.51.0) (2026-12-15)


### Features

* **fleet:** halt mode stops feeds and wakes until resume or replenish ([#1383](https://github.com/intigraph/shantytown/issues/1383)) ([411dc3c](https://github.com/intigraph/shantytown/commit/411dc3cf02a7afb696890b3943599ca5297a6a78))

## [0.50.0](https://github.com/intigraph/shantytown/compare/v0.49.2...v0.50.0) (2026-12-14)


### Features

* **tend:** account for every new-seeds id per pass with its notice lag ([#1374](https://github.com/intigraph/shantytown/issues/1374)) ([8fe8584](https://github.com/intigraph/shantytown/commit/8fe8584e52df682606ab81d0160f04f11a5a2388))


### Bug Fixes

* **tend:** bound stranded-owner notice retries and rotate them fairly ([#1375](https://github.com/intigraph/shantytown/issues/1375)) ([1bb5549](https://github.com/intigraph/shantytown/commit/1bb554903c6344fd1bf3b58ccf1c99ce0319b139))

## [0.49.2](https://github.com/intigraph/shantytown/compare/v0.49.1...v0.49.2) (2026-12-14)


### Bug Fixes

* **ci-red:** notify a red PR head's owner once, not once per event ([#1330](https://github.com/intigraph/shantytown/issues/1330)) ([a0d03bf](https://github.com/intigraph/shantytown/commit/a0d03bf98eaa8391a259e1562cd5af67e7ff0085))

## [0.49.1](https://github.com/intigraph/shantytown/compare/v0.49.0...v0.49.1) (2026-12-14)


### Bug Fixes

* **operator:** preserve configured labels in typed directive and deferred queries ([#1369](https://github.com/intigraph/shantytown/issues/1369)) ([1ff4b49](https://github.com/intigraph/shantytown/commit/1ff4b4916d13dfcfd17f93c9c34f7d4da7f4fbfc))
* **recruit:** gate acceptance waits and bind retries to report time ([#1372](https://github.com/intigraph/shantytown/issues/1372)) ([df16bf4](https://github.com/intigraph/shantytown/commit/df16bf4e27f3ae05709f4f5fd0f8182b696669a7))
* **review:** check stack ownership and allowed dependencies in every review round ([#1376](https://github.com/intigraph/shantytown/issues/1376)) ([a77daa4](https://github.com/intigraph/shantytown/commit/a77daa494412f3016d1282672af5798e8f99b2ab))

## [0.49.0](https://github.com/intigraph/shantytown/compare/v0.48.0...v0.49.0) (2026-12-13)


### Features

* **hold:** split launch/deploy-hold status from builds-held status ([#1362](https://github.com/intigraph/shantytown/issues/1362)) ([225da4a](https://github.com/intigraph/shantytown/commit/225da4aa3b68c6537384770e5dad625ceb73de4f))
* **jobs:** record terminal runs through Camayoc on opt-in ([#1286](https://github.com/intigraph/shantytown/issues/1286)) ([c48ce8f](https://github.com/intigraph/shantytown/commit/c48ce8f815da4eb4c268a55a52786f435c6b2f60))
* **work:** route lapsed Seeds gates to owners and administrators ([#1282](https://github.com/intigraph/shantytown/issues/1282)) ([215ae89](https://github.com/intigraph/shantytown/commit/215ae89c578bb37326d38e3ce4a0038895c9243f))


### Bug Fixes

* **backstop:** resolve the administrator from crew cards, not a name in source ([#1338](https://github.com/intigraph/shantytown/issues/1338)) ([f190669](https://github.com/intigraph/shantytown/commit/f190669a116780df917d55ecc1ba18c929ba807a))
* **capture:** isolate profile failures and alert on overdue statements ([#1368](https://github.com/intigraph/shantytown/issues/1368)) ([70554d3](https://github.com/intigraph/shantytown/commit/70554d31121a4a598b7f4b7e72317e65eec5686a))
* **checkpoint:** keep a created PR number as unverified when its read-back fails ([#1356](https://github.com/intigraph/shantytown/issues/1356)) ([755e045](https://github.com/intigraph/shantytown/commit/755e0458677a396fc13c16391553ee878f0f2279))
* **checkpoint:** keep unfinished work as a pushed branch, not a PR ([#1344](https://github.com/intigraph/shantytown/issues/1344)) ([2c27fa4](https://github.com/intigraph/shantytown/commit/2c27fa45348b3542ff8aa7f06fa02fa08e3d1f66))
* **context:** read Quechua and legacy episode links once ([#1351](https://github.com/intigraph/shantytown/issues/1351)) ([8a35a75](https://github.com/intigraph/shantytown/commit/8a35a754e0c96afc7112e91a84e6e5f0ddb70ad0))
* **crew-lanes:** read the ontology namespace from the deployment ([#1339](https://github.com/intigraph/shantytown/issues/1339)) ([1483bb3](https://github.com/intigraph/shantytown/commit/1483bb3fe429fda8433ab62a7e2f99a8bc9a24dd))
* **deferrals:** one deadline for candidate selection, projection and certification ([#1367](https://github.com/intigraph/shantytown/issues/1367)) ([8941f2a](https://github.com/intigraph/shantytown/commit/8941f2ac136fcb82dfa9b8e08c93d3f442cfb284))
* **defer:** verify native external gates on Seeds ([#1355](https://github.com/intigraph/shantytown/issues/1355)) ([e967da3](https://github.com/intigraph/shantytown/commit/e967da305759b1b6db322ed7259628ce225d39ae))
* **deps:** raise cryptography to 50.0.0 for security fixes ([#1349](https://github.com/intigraph/shantytown/issues/1349)) ([ac4d0e6](https://github.com/intigraph/shantytown/commit/ac4d0e6c786375358a56237653470adc350f167b))
* **ephemeral:** reserve launch names until retry cleanup finishes ([#1366](https://github.com/intigraph/shantytown/issues/1366)) ([a59d4d3](https://github.com/intigraph/shantytown/commit/a59d4d3ccdd57059dc42c63092cb5beb3d9a8321))
* **ephemeral:** skip result reporting and backoff for requeued launches ([#1359](https://github.com/intigraph/shantytown/issues/1359)) ([7c95a67](https://github.com/intigraph/shantytown/commit/7c95a67600d84083bab1511a1a833bea7dc42816))
* **gate-backstop:** no built-in second-hop recipient ([#1350](https://github.com/intigraph/shantytown/issues/1350)) ([7a38431](https://github.com/intigraph/shantytown/commit/7a384311c834964139d87def1a22f2c4f85d3438))
* **notify:** log a failed stall read by class and category, never its text ([#1345](https://github.com/intigraph/shantytown/issues/1345)) ([8364971](https://github.com/intigraph/shantytown/commit/83649715a3acf6380416656eea3052ea069a6cdd))
* **pendant:** publish no aliases and no operational directive ([#1343](https://github.com/intigraph/shantytown/issues/1343)) ([fa4ea55](https://github.com/intigraph/shantytown/commit/fa4ea55bd748853dc8c9c5bbdf9275f72c0f91c3))
* **pr-events:** defer a triage or fix event when its verdict comments are unreadable ([#1341](https://github.com/intigraph/shantytown/issues/1341)) ([0a3f227](https://github.com/intigraph/shantytown/commit/0a3f227bb40234d458fe07c8dda28caaddb40c7f))
* **pr-events:** defer a triage/fix event when its verdict comments are unreadable ([0a3f227](https://github.com/intigraph/shantytown/commit/0a3f227bb40234d458fe07c8dda28caaddb40c7f))
* **provision:** verify selected MCP servers before writing workspace kits ([#1360](https://github.com/intigraph/shantytown/issues/1360)) ([6c7ca4a](https://github.com/intigraph/shantytown/commit/6c7ca4ab546f3476e194ad1582e63938b5ec6298))
* **spawn:** preserve replaced reservations during admission ([#1371](https://github.com/intigraph/shantytown/issues/1371)) ([b12294b](https://github.com/intigraph/shantytown/commit/b12294b775dfda307045f5efa632cb2b9e70df33))
* **spawn:** refuse an implicit PR binding when the brief excludes PR work ([#1332](https://github.com/intigraph/shantytown/issues/1332)) ([b146b12](https://github.com/intigraph/shantytown/commit/b146b1261708247799da8be909d3f8b9c6a9aeeb))
* **untracked:** keep a hooked verdict 10 min unless the agent's own write moves its hook ([#1333](https://github.com/intigraph/shantytown/issues/1333)) ([30bb1be](https://github.com/intigraph/shantytown/commit/30bb1be2fdb07943517c33d342fc4e1e3a43edd6))
* **workflow,notify:** say when a crew read is partial or failed ([#1342](https://github.com/intigraph/shantytown/issues/1342)) ([efed254](https://github.com/intigraph/shantytown/commit/efed2543788be135cc6d99cc7aedd5161e460e5d))
* **work:** retain guarded label coverage alongside native gate tests ([#1352](https://github.com/intigraph/shantytown/issues/1352)) ([b622141](https://github.com/intigraph/shantytown/commit/b622141408fe07f8f25940f12f5ee331c41aa7f2))


### Performance Improvements

* **reap:** stop listing ignored files in the ended-tree status check ([#1361](https://github.com/intigraph/shantytown/issues/1361)) ([c997d92](https://github.com/intigraph/shantytown/commit/c997d920d2d1e3b19765e6347a6e975a8d8e88fb))


### Documentation

* **ephemeral:** state the PID-namespace limit on user scopes in Codex jobs ([#1370](https://github.com/intigraph/shantytown/issues/1370)) ([af76ad0](https://github.com/intigraph/shantytown/commit/af76ad048601d4c361750bf4822f914e43d462a7))
* **source:** refer to the operator by role in comments, docstrings, messages and tests ([#1347](https://github.com/intigraph/shantytown/issues/1347)) ([5252f72](https://github.com/intigraph/shantytown/commit/5252f72ee508dc103f3d5ccf1c1364a81e155e9e))


### Tests

* **ephemeral:** compare report contents independent of directory order ([#1328](https://github.com/intigraph/shantytown/issues/1328)) ([00d3cf1](https://github.com/intigraph/shantytown/commit/00d3cf1c8fb0c44687e3954a8ea286dee5d55198))
* **ephemeral:** pin every job ending to the job's actor and document it ([#1364](https://github.com/intigraph/shantytown/issues/1364)) ([4b84f0a](https://github.com/intigraph/shantytown/commit/4b84f0aecc24bc390fb6fc696d0b6a3f9b642e08))
* **pr-events:** isolate delivery harness and model comment endpoints ([#1336](https://github.com/intigraph/shantytown/issues/1336)) ([c52a2c0](https://github.com/intigraph/shantytown/commit/c52a2c09525938b902f3af0f0001e6438f450f45))
* **prime:** isolate completed worker cleanup from startup latency ([#1348](https://github.com/intigraph/shantytown/issues/1348)) ([d74809b](https://github.com/intigraph/shantytown/commit/d74809b5c0e1dad6415ffba6c5e8ab45aeddb90f))
* replace deployment host, service and path names with placeholders ([#1340](https://github.com/intigraph/shantytown/issues/1340)) ([78acf8e](https://github.com/intigraph/shantytown/commit/78acf8e0e714bf014781c9ec06dbedd020f406a7))
* replace the second host's machine name and the operator account name ([5caaf2e](https://github.com/intigraph/shantytown/commit/5caaf2ef4b59e861fa524085a5dc130ad735b8b0))
* replace the second host's name and the operator account with placeholders ([#1346](https://github.com/intigraph/shantytown/issues/1346)) ([5caaf2e](https://github.com/intigraph/shantytown/commit/5caaf2ef4b59e861fa524085a5dc130ad735b8b0))

## [0.48.0](https://github.com/intigraph/shantytown/compare/v0.47.0...v0.48.0) (2026-12-13)


### Features

* **crew-lanes:** Core-only lane shape, one serialized writer, consumer re-check ([#1315](https://github.com/intigraph/shantytown/issues/1315)) ([be03d70](https://github.com/intigraph/shantytown/commit/be03d70ee230bb37413d7057bd4ed2f7a9a5b81a))
* **session_budget:** declare context capacity per harness ([#1300](https://github.com/intigraph/shantytown/issues/1300)) ([3b9537b](https://github.com/intigraph/shantytown/commit/3b9537be5b6dea9546bb4a7a795a998a4918a806))
* **watch:** run one frozen watch to its window end without a crew pane ([#1324](https://github.com/intigraph/shantytown/issues/1324)) ([b04e56b](https://github.com/intigraph/shantytown/commit/b04e56b9346f2da5c71bd39888148165c45c2671))
* **watch:** sample a frozen watch spec from Prometheus, failing closed ([#1322](https://github.com/intigraph/shantytown/issues/1322)) ([acafe38](https://github.com/intigraph/shantytown/commit/acafe3877b8c9c6a7baa1c31b5408c767917b136))


### Bug Fixes

* **codex:** verify crew startup and inbox delivery and show active turns ([#1278](https://github.com/intigraph/shantytown/issues/1278)) ([f9cac75](https://github.com/intigraph/shantytown/commit/f9cac75bb82b257ec5f0419951082a01ed23769b))
* **codex:** wait for crew input readiness and show active rollout turns ([f9cac75](https://github.com/intigraph/shantytown/commit/f9cac75bb82b257ec5f0419951082a01ed23769b))
* **ephemeral:** an unreadable kit at launch no longer blames the job's own MCP servers ([#1320](https://github.com/intigraph/shantytown/issues/1320)) ([9033620](https://github.com/intigraph/shantytown/commit/9033620e8fb7a9f07566c92e9df60b1b58f6ee83))
* **ephemeral:** controller-recorded job results carry the job identity ([#1309](https://github.com/intigraph/shantytown/issues/1309)) ([57f79bc](https://github.com/intigraph/shantytown/commit/57f79bcdddb52f0a96be0663ef2ec414409574a0))
* **ephemeral:** give the evidence child create its own bound; record why a write is unknown ([#1310](https://github.com/intigraph/shantytown/issues/1310)) ([89cc498](https://github.com/intigraph/shantytown/commit/89cc49812381e0dd282040660d0552813337f1bb))
* **ephemeral:** requeue a launch refused only because admission was busy ([#1317](https://github.com/intigraph/shantytown/issues/1317)) ([0fd3660](https://github.com/intigraph/shantytown/commit/0fd3660c6c617dac5039888879009d9788a4ab6c))
* **queue:** a reorder within Now reads Now alone ([#1319](https://github.com/intigraph/shantytown/issues/1319)) ([cb942b8](https://github.com/intigraph/shantytown/commit/cb942b826263ef2da71c08d015b75dba0abaa970))
* **queue:** refuse promotion flags on a reorder within Now ([#1313](https://github.com/intigraph/shantytown/issues/1313)) ([d2babb2](https://github.com/intigraph/shantytown/commit/d2babb2aeba71d6ff8f436bf1c7536bd188fbe00))
* **queue:** reordering within Now needs a complete read, not the operator quote ([#1308](https://github.com/intigraph/shantytown/issues/1308)) ([2321742](https://github.com/intigraph/shantytown/commit/2321742925922fec5a31e793a7323bf2d823b7ca))
* **sd:** a busy sd read never widens the inbox to the compatibility listing ([#1306](https://github.com/intigraph/shantytown/issues/1306)) ([388ccc7](https://github.com/intigraph/shantytown/commit/388ccc75af6d0f2767d1690e1246bdfff7dc6f69))
* **seeds:** bound projection watermark retries with two timeout slots ([#1299](https://github.com/intigraph/shantytown/issues/1299)) ([38c4596](https://github.com/intigraph/shantytown/commit/38c45969eb282b8df74998593de31437541a0742))
* **seeds:** cap hook restarts separately so a Stop read keeps its entity repairs ([#1329](https://github.com/intigraph/shantytown/issues/1329)) ([83f1f31](https://github.com/intigraph/shantytown/commit/83f1f31854ef6781f22ec7579e78dee91fe98eba))
* **seeds:** pool bounded projection watermark timeout attempts (aegis-jpgj) ([38c4596](https://github.com/intigraph/shantytown/commit/38c45969eb282b8df74998593de31437541a0742))
* **spawn:** announce an adopted item PR and add --no-pr for task jobs ([#1331](https://github.com/intigraph/shantytown/issues/1331)) ([98f81c0](https://github.com/intigraph/shantytown/commit/98f81c0a1007b472a406d65942fc04d98af00779))
* **spawn:** bound GitHub REST drains and skip closed PR history ([#1311](https://github.com/intigraph/shantytown/issues/1311)) ([153920f](https://github.com/intigraph/shantytown/commit/153920f13369777e0cd6fecebf29759a71598d5c))
* **spawn:** scan ended jobs' settings outside the ledger lock during reap ([#1312](https://github.com/intigraph/shantytown/issues/1312)) ([23881d7](https://github.com/intigraph/shantytown/commit/23881d778c0be693ceac1b4225e833b5d768e3f3))
* **stop hooks:** one owner projection per stop, shared by every hook ([#1318](https://github.com/intigraph/shantytown/issues/1318)) ([916aef7](https://github.com/intigraph/shantytown/commit/916aef7c6645b00cd9f221469c82a53356011ddc))
* **stop:** keep a moved-watermark owner read from blanking every waiting stop hook ([#1302](https://github.com/intigraph/shantytown/issues/1302)) ([533ce77](https://github.com/intigraph/shantytown/commit/533ce77c11008d73309b990e6b4fc20959c39940))
* **tend:** reserve the new-seeds notice next to the shared notifier ([#1307](https://github.com/intigraph/shantytown/issues/1307)) ([499a0a7](https://github.com/intigraph/shantytown/commit/499a0a738216a3b4ceee655010d88c5d93ad6d06))
* **tmux:** frame long Codex bodies and submit only once the paste settles ([#1323](https://github.com/intigraph/shantytown/issues/1323)) ([d395f47](https://github.com/intigraph/shantytown/commit/d395f471d7ff07f73698ab53b7866c56bd6de8c6))
* **watch:** bind samples to their instant, bound the whole read, survive broken HTTP ([#1327](https://github.com/intigraph/shantytown/issues/1327)) ([58c869f](https://github.com/intigraph/shantytown/commit/58c869faec4ba4f70a43fe6a96f3fe72386b9f19))


### Performance Improvements

* **tend:** bound orphan inspection before admission and reuse stash proofs ([#1316](https://github.com/intigraph/shantytown/issues/1316)) ([41d74a1](https://github.com/intigraph/shantytown/commit/41d74a1386c16d25ba35d37cad0e16bb5f63bb61))


### Tests

* **memory:** inject lost reply after durable commit instead of racing cleanup ([94ba3f1](https://github.com/intigraph/shantytown/commit/94ba3f18bcf73acf354db6382c0ea12c8deed217))
* **memory:** isolate durable evidence from worker cleanup latency ([#1305](https://github.com/intigraph/shantytown/issues/1305)) ([94ba3f1](https://github.com/intigraph/shantytown/commit/94ba3f18bcf73acf354db6382c0ea12c8deed217))
* **recruit:** drive success-path socket budgets by readiness, not wall clock ([#1314](https://github.com/intigraph/shantytown/issues/1314)) ([3c13124](https://github.com/intigraph/shantytown/commit/3c1312427d48f813476c48015af45d9f0e32bef2))

## [0.47.0](https://github.com/intigraph/shantytown/compare/v0.46.0...v0.47.0) (2026-12-13)


### Features

* **ephemeral:** yield a single offload slot to foreground activity ([#1293](https://github.com/intigraph/shantytown/issues/1293)) ([00259be](https://github.com/intigraph/shantytown/commit/00259be4cb7e2a659454ff56dde738c986dc3f43))
* **jobs:** declare a disabled scheduled job and verify its digest ([#1269](https://github.com/intigraph/shantytown/issues/1269)) ([3a4a10e](https://github.com/intigraph/shantytown/commit/3a4a10e47859bceb2482d74959b893b96582e982))
* **jobs:** declare one Chaski ScheduledJob node with st work jobs declare ([3a4a10e](https://github.com/intigraph/shantytown/commit/3a4a10e47859bceb2482d74959b893b96582e982))
* **pr-events:** attribute main-red fix jobs to chaski ([#1255](https://github.com/intigraph/shantytown/issues/1255)) ([4832f5c](https://github.com/intigraph/shantytown/commit/4832f5c0adb65a8a62a6ca8c11ecd4a90f1d912d))
* **seeds:** opt item and context reads into strict RDF cells ([#1283](https://github.com/intigraph/shantytown/issues/1283)) ([610abdd](https://github.com/intigraph/shantytown/commit/610abdd8547ce8d86e6f6fb4207382c2cb42342e))
* **spawn:** drain Chaski ready-work events into one pool task ticket ([#1256](https://github.com/intigraph/shantytown/issues/1256)) ([9e518a2](https://github.com/intigraph/shantytown/commit/9e518a2124d3271c55469e21e3778ab34cf0f431))
* **spawn:** recheck stale blockers before admitting a Chaski chase task ([#1263](https://github.com/intigraph/shantytown/issues/1263)) ([7e6e8aa](https://github.com/intigraph/shantytown/commit/7e6e8aa09ee51ceae748496e81f7c9f11d9196bd))
* **triage:** route new and unranked seed notices by role ([#1279](https://github.com/intigraph/shantytown/issues/1279)) ([9103d31](https://github.com/intigraph/shantytown/commit/9103d31747ace870d1ad82c7fced9d6854c0bc6e))


### Bug Fixes

* **anchor:** retain crew plate revision and source transaction ([#1265](https://github.com/intigraph/shantytown/issues/1265)) ([39511ab](https://github.com/intigraph/shantytown/commit/39511aba88e395a3332ab9e942ef15cb1980627a))
* **anchor:** retain crew plate revision and transaction from existing reads ([39511ab](https://github.com/intigraph/shantytown/commit/39511aba88e395a3332ab9e942ef15cb1980627a))
* **crew:** stop reporting attended ephemeral jobs as manual mode ([c205051](https://github.com/intigraph/shantytown/commit/c205051127513d74d8448513d4773f809e724424))
* **cycle:** give one durable retry for a withdrawn checkpoint refusal ([#1292](https://github.com/intigraph/shantytown/issues/1292)) ([403944c](https://github.com/intigraph/shantytown/commit/403944c7bcaec36f9d8139bb1e29427a7db6beb0))
* **ephemeral:** accept list-allocated job names in launch and incident binding checks ([#1280](https://github.com/intigraph/shantytown/issues/1280)) ([3ae95c5](https://github.com/intigraph/shantytown/commit/3ae95c57d0512eec10b4a1573a20e330124200e9))
* **ephemeral:** deliver verified closed run evidence and one parent summary ([#1270](https://github.com/intigraph/shantytown/issues/1270)) ([5ad67f2](https://github.com/intigraph/shantytown/commit/5ad67f2146038f4dd288b2018f15bcf81c18a6e0))
* **ephemeral:** one job-name rule for identity checks, so list names qualify ([#1290](https://github.com/intigraph/shantytown/issues/1290)) ([f19b638](https://github.com/intigraph/shantytown/commit/f19b638fc52ae5dd1af2e8ee3e2bd06a090b1b12))
* **ephemeral:** post run results as verified item comments again ([#1261](https://github.com/intigraph/shantytown/issues/1261)) ([f87ee03](https://github.com/intigraph/shantytown/commit/f87ee03800d470d53430bddd2abbef31d718d605))
* **ephemeral:** preserve evidence pointers in routed stop events ([#1289](https://github.com/intigraph/shantytown/issues/1289)) ([e343337](https://github.com/intigraph/shantytown/commit/e3433373897be6865a104e78d631f30506e889d4))
* **ephemeral:** the worktree reap holds the spawn lock only to claim and record ([#1237](https://github.com/intigraph/shantytown/issues/1237)) ([4b9c71b](https://github.com/intigraph/shantytown/commit/4b9c71b8cea653ecce2f09b9e407be1c5f0b540b))
* **forge:** honour a standing request-changes verdict before Forgejo landing ([#1287](https://github.com/intigraph/shantytown/issues/1287)) ([c0707a9](https://github.com/intigraph/shantytown/commit/c0707a9aea0dba4fd225f66e42f32c41fe75c6a6))
* **forgejo:** run the native landing helper through Python ([#1267](https://github.com/intigraph/shantytown/issues/1267)) ([a7070c3](https://github.com/intigraph/shantytown/commit/a7070c32a19b5605f86604a54f14c1e7e40487eb))
* **gaming:** attribute runtimes reparented during the slowdown ownership check ([#1281](https://github.com/intigraph/shantytown/issues/1281)) ([a73634f](https://github.com/intigraph/shantytown/commit/a73634f40ac664b0d5f4fcb0011b33c520761a49))
* **gate:** an outstanding REQUEST CHANGES blocks merge until a later current-head APPROVE ([#1271](https://github.com/intigraph/shantytown/issues/1271)) ([e6b5377](https://github.com/intigraph/shantytown/commit/e6b53775ad16053c46287235aa9c2bf07ed7835e))
* **launchable:** read approval_policy=never as noask, not manual ([#1276](https://github.com/intigraph/shantytown/issues/1276)) ([c205051](https://github.com/intigraph/shantytown/commit/c205051127513d74d8448513d4773f809e724424))
* **pr_events:** attribute PR lifecycle triage launches to Chaski ([#1291](https://github.com/intigraph/shantytown/issues/1291)) ([8ede800](https://github.com/intigraph/shantytown/commit/8ede800839bac630589a9fff7de974b00e788c04))
* **pr_events:** attribute PR-lifecycle triage launches to Chaski (aegis-ym0) ([8ede800](https://github.com/intigraph/shantytown/commit/8ede800839bac630589a9fff7de974b00e788c04))
* **provision:** preserve repository-owned skills in direct link_skills ([#1288](https://github.com/intigraph/shantytown/issues/1288)) ([80dae20](https://github.com/intigraph/shantytown/commit/80dae20576f09b0252f3b514e9d033985e7559d7))
* **provision:** preserve repository-owned skills in direct link_skills (aegis-20f9) ([80dae20](https://github.com/intigraph/shantytown/commit/80dae20576f09b0252f3b514e9d033985e7559d7))
* **queue:** leaving Now never needs the capped queue read ([#1296](https://github.com/intigraph/shantytown/issues/1296)) ([898d65d](https://github.com/intigraph/shantytown/commit/898d65d9b957d32f487575889a59c5880db2934a))
* **queue:** leaving Now never needs the capped queue read (aegis-4uog) ([898d65d](https://github.com/intigraph/shantytown/commit/898d65d9b957d32f487575889a59c5880db2934a))
* **queue:** verify intake rank and name full lane candidates before writes ([#1294](https://github.com/intigraph/shantytown/issues/1294)) ([920049e](https://github.com/intigraph/shantytown/commit/920049efce10f87d419a16f056b47ff5e03c6a97))
* **recruit:** back off failed and refused launches 6 h; record busy-admission cause ([#1251](https://github.com/intigraph/shantytown/issues/1251)) ([2f376cc](https://github.com/intigraph/shantytown/commit/2f376ccbf0dcc27aeee4e631fe4ead292b76aa04))
* **runs:** pin the published workflow when starting Shuttle ([#1264](https://github.com/intigraph/shantytown/issues/1264)) ([1bf78a5](https://github.com/intigraph/shantytown/commit/1bf78a55eacfc7caade133760b6be5746d0452b9))
* **spawn:** a base is red only on checks the branch requires ([#1297](https://github.com/intigraph/shantytown/issues/1297)) ([626a7bc](https://github.com/intigraph/shantytown/commit/626a7bcc68f64e0f47b7156c299e402906de2af1))
* **spawn:** hold the ledger lock only to reserve and to commit ([#1277](https://github.com/intigraph/shantytown/issues/1277)) ([b76cc47](https://github.com/intigraph/shantytown/commit/b76cc474948240c7796878372c1cee5cae05942f))
* **spawn:** hold the ledger lock only to reserve and to commit (aegis-wye3.2) ([b76cc47](https://github.com/intigraph/shantytown/commit/b76cc474948240c7796878372c1cee5cae05942f))
* **spawn:** keep teardown and drain I/O outside the ledger lock ([#1298](https://github.com/intigraph/shantytown/issues/1298)) ([d00188a](https://github.com/intigraph/shantytown/commit/d00188a79349df736cd7d19ce5b1462bd009cafb))
* **spawn:** send CI RED owner notices before the drain spawns jobs ([#1243](https://github.com/intigraph/shantytown/issues/1243)) ([1c0b17c](https://github.com/intigraph/shantytown/commit/1c0b17c5c194618c27c648e028fb49267376f399))
* **spawn:** teardown and the drain keep tracker and git I/O outside the ledger lock ([d00188a](https://github.com/intigraph/shantytown/commit/d00188a79349df736cd7d19ce5b1462bd009cafb))
* **stop:** share owner plate reads across stop hooks and read once ([#1284](https://github.com/intigraph/shantytown/issues/1284)) ([7b2da4f](https://github.com/intigraph/shantytown/commit/7b2da4f6667080bbd8d481ab7ee21370b2fa6938))
* **tend:** publish read-only census when launch admission is busy ([#1262](https://github.com/intigraph/shantytown/issues/1262)) ([2f08cc9](https://github.com/intigraph/shantytown/commit/2f08cc972b92e273efd8b641685e8a47dc6d8e9d))
* **triage:** skip PRs whose head is in the merge queue ([#1285](https://github.com/intigraph/shantytown/issues/1285)) ([ad2fbbc](https://github.com/intigraph/shantytown/commit/ad2fbbcb2e8ce77e3d1300466a98a492a26213ac))
* **work:** verify cleared assignee readback ([#1192](https://github.com/intigraph/shantytown/issues/1192)) ([f99275b](https://github.com/intigraph/shantytown/commit/f99275b3af4e11276bedaffcbf004759a8f81516))


### Code Refactoring

* **recruit:** remove the never-filled repo_full field and its repo-full skip ([#1273](https://github.com/intigraph/shantytown/issues/1273)) ([61273f2](https://github.com/intigraph/shantytown/commit/61273f2ff5823e090848d31c641c030c889e61ab))
* **recruit:** remove the never-filled repo_full field and its repo-full skip (aegis-cd3) ([61273f2](https://github.com/intigraph/shantytown/commit/61273f2ff5823e090848d31c641c030c889e61ab))


### Tests

* **checkpoint:** track the original child through timeout cleanup ([#1268](https://github.com/intigraph/shantytown/issues/1268)) ([079cbaa](https://github.com/intigraph/shantytown/commit/079cbaafad0ec0c5fc7e16e76c31182d41884a5d))
* **governor:** expire the caller deadline after remote admission ([#1266](https://github.com/intigraph/shantytown/issues/1266)) ([a96579c](https://github.com/intigraph/shantytown/commit/a96579c89bad42014e7238d9064c87c02e399e6c))
* **inbox:** expect the files tracker to store labels as a list ([#1272](https://github.com/intigraph/shantytown/issues/1272)) ([0291c4d](https://github.com/intigraph/shantytown/commit/0291c4de8102fb1bd42894c0ea9acbb25609b7ff))
* **pr-events:** lock thread no-source and main-red retry attribution ([#1295](https://github.com/intigraph/shantytown/issues/1295)) ([a1b2ebf](https://github.com/intigraph/shantytown/commit/a1b2ebf140c43f99f30756afb4dd18415c04991d))
* **quiet-time:** exercise shared worker launch during Steam activity ([#1257](https://github.com/intigraph/shantytown/issues/1257)) ([126368c](https://github.com/intigraph/shantytown/commit/126368ce881cecb0ebae9aadba5e9a5ceab32384))

## [0.46.0](https://github.com/intigraph/shantytown/compare/v0.45.5...v0.46.0) (2026-12-12)


### Features

* **pr-events:** attribute ci-red fix jobs to chaski ([#1246](https://github.com/intigraph/shantytown/issues/1246)) ([4167d16](https://github.com/intigraph/shantytown/commit/4167d168f62a34b09ee68c6d98e509e30f467b6b))


### Bug Fixes

* **ephemeral:** store each run in a closed child and post one bounded summary ([#1249](https://github.com/intigraph/shantytown/issues/1249)) ([7e200f5](https://github.com/intigraph/shantytown/commit/7e200f52b3604d07f78cf9a1097cac2951916c5b))
* **reap:** fetch each repository once per pass and rotate kept job trees ([#1236](https://github.com/intigraph/shantytown/issues/1236)) ([32ddfa9](https://github.com/intigraph/shantytown/commit/32ddfa91da8b23948a02db75f68c75df3872be8c))


### Tests

* **recruit:** seed the 4000-record ledger without per-record fsync ([#1252](https://github.com/intigraph/shantytown/issues/1252)) ([7cb2d3a](https://github.com/intigraph/shantytown/commit/7cb2d3aed519c8d92ce73cb56b4fac6e4b2e171b))
* **storage:** disable detached maintenance on fixture remotes ([#1253](https://github.com/intigraph/shantytown/issues/1253)) ([519400f](https://github.com/intigraph/shantytown/commit/519400fe571b72ba9e72762adef204f77d843058))

## [0.45.5](https://github.com/intigraph/shantytown/compare/v0.45.4...v0.45.5) (2026-12-12)


### Bug Fixes

* **crew:** ignore ephemeral Codex worktree trust churn in settings drift ([#1245](https://github.com/intigraph/shantytown/issues/1245)) ([fbe0137](https://github.com/intigraph/shantytown/commit/fbe013771c8927a2535c21e60ddb6681333c7623))

## [0.45.4](https://github.com/intigraph/shantytown/compare/v0.45.3...v0.45.4) (2026-12-12)


### Bug Fixes

* **spawn:** the pool fill reads the ledger once, outside the lock ([#1239](https://github.com/intigraph/shantytown/issues/1239)) ([c3a10d4](https://github.com/intigraph/shantytown/commit/c3a10d4c9c739c890adb36971c16fd1b301f1eb3))

## [0.45.3](https://github.com/intigraph/shantytown/compare/v0.45.2...v0.45.3) (2026-12-12)


### Bug Fixes

* **cleanup:** .pytest_cache and mdbook output beside book.toml are build debris ([#1233](https://github.com/intigraph/shantytown/issues/1233)) ([ca58e49](https://github.com/intigraph/shantytown/commit/ca58e49e070d911e8a9e036aa4c22618eb33c1ff))
* **ephemeral:** prove st's gitignored kit on orphan trees like its untracked kit ([#1231](https://github.com/intigraph/shantytown/issues/1231)) ([8e46ecb](https://github.com/intigraph/shantytown/commit/8e46ecb6d831cd0c155cb554b31b5e1eb07bbc03))
* **ephemeral:** prove st's gitignored kit on orphan trees like its untracked kit ([#1231](https://github.com/intigraph/shantytown/issues/1231)) ([#1232](https://github.com/intigraph/shantytown/issues/1232)) ([2fd5468](https://github.com/intigraph/shantytown/commit/2fd54683ae3261af48c6f8f0d593f30ea48e0a44))
* **spawn:** use declared Forgejo job files for controller reads ([#1234](https://github.com/intigraph/shantytown/issues/1234)) ([328047f](https://github.com/intigraph/shantytown/commit/328047f15de38d4e8bc4984bf3bad7f8dfa5d007))
* **tend:** bound tree cleanup and isolate stall delivery keys by recipient (aegis-kmn) ([2fd5468](https://github.com/intigraph/shantytown/commit/2fd54683ae3261af48c6f8f0d593f30ea48e0a44))

## [0.45.2](https://github.com/intigraph/shantytown/compare/v0.45.1...v0.45.2) (2026-12-12)


### Bug Fixes

* **codex:** frame crew startup bodies and settle before submitting ([#1229](https://github.com/intigraph/shantytown/issues/1229)) ([6aede01](https://github.com/intigraph/shantytown/commit/6aede01b5d4e0095dd5923b5cbf03c81657fc06b))

## [0.45.1](https://github.com/intigraph/shantytown/compare/v0.45.0...v0.45.1) (2026-12-12)


### Bug Fixes

* **ephemeral:** orphan worktrees judge only their own stashes ([#1225](https://github.com/intigraph/shantytown/issues/1225)) ([7f14967](https://github.com/intigraph/shantytown/commit/7f149676f84e7ca957977b6c5574a742028e3fb8))
* **ephemeral:** orphan worktrees judge only their own stashes; record long cleanup-lock holds ([7f14967](https://github.com/intigraph/shantytown/commit/7f149676f84e7ca957977b6c5574a742028e3fb8))
* **triage:** read the Codex 0.177 composer when its footer is gone ([#1223](https://github.com/intigraph/shantytown/issues/1223)) ([afef0ea](https://github.com/intigraph/shantytown/commit/afef0ea9ab6651a0da7787d7f4a276474c8ed633))

## [0.45.0](https://github.com/intigraph/shantytown/compare/v0.44.0...v0.45.0) (2026-12-12)


### Features

* **spawn:** the ephemeral pool recruits by default ([#1220](https://github.com/intigraph/shantytown/issues/1220)) ([0f2f281](https://github.com/intigraph/shantytown/commit/0f2f281d79d7ae935f6673b318c6ae97e850addd))


### Bug Fixes

* **codex:** keep the shared daemon package at the role's release and report drift ([#1222](https://github.com/intigraph/shantytown/issues/1222)) ([055cb5f](https://github.com/intigraph/shantytown/commit/055cb5f0dedc6486ac5bdf74ef24bb133006d7c6))

## [0.44.0](https://github.com/intigraph/shantytown/compare/v0.43.1...v0.44.0) (2026-12-12)


### Features

* **spawn:** the ephemeral pool recruits from ranked ready work ([#1217](https://github.com/intigraph/shantytown/issues/1217)) ([03b430b](https://github.com/intigraph/shantytown/commit/03b430b271d6e15e21ca0ef9035371fa0c11860d))

## [0.43.1](https://github.com/intigraph/shantytown/compare/v0.43.0...v0.43.1) (2026-12-12)


### Bug Fixes

* **ephemeral:** sweep rotates past held trees; pressure starts at floor plus headroom ([#1216](https://github.com/intigraph/shantytown/issues/1216)) ([cda15ff](https://github.com/intigraph/shantytown/commit/cda15fff6ba086c61e3acfbbbda3617cd5df4b0b))

## [0.43.0](https://github.com/intigraph/shantytown/compare/v0.42.4...v0.43.0) (2026-12-12)


### Features

* **storage:** st owns fleet storage lifecycle; scoped stash holds free 270G of eph trees ([#1207](https://github.com/intigraph/shantytown/issues/1207)) ([ea2846c](https://github.com/intigraph/shantytown/commit/ea2846ce42d8b61c43963083f657247c20543e8c))
* **storage:** st owns fleet storage lifecycle: owner+TTL records, reaper, scoped stash holds (aegis-wye3) ([ea2846c](https://github.com/intigraph/shantytown/commit/ea2846ce42d8b61c43963083f657247c20543e8c))

## [0.42.4](https://github.com/intigraph/shantytown/compare/v0.42.3...v0.42.4) (2026-12-12)


### Bug Fixes

* **cleanup:** keep git I/O outside the cleanup lock; reap only below the floor ([3309cd9](https://github.com/intigraph/shantytown/commit/3309cd9268c26a46058389a117d3a09998b80c57))
* **cleanup:** never hold the cleanup lock across git or gh I/O ([#1211](https://github.com/intigraph/shantytown/issues/1211)) ([3309cd9](https://github.com/intigraph/shantytown/commit/3309cd9268c26a46058389a117d3a09998b80c57))

## [0.42.3](https://github.com/intigraph/shantytown/compare/v0.42.2...v0.42.3) (2026-12-12)


### Bug Fixes

* **triage:** ignore the Codex 0.177.1 composer frame rule ([#1208](https://github.com/intigraph/shantytown/issues/1208)) ([e63eb60](https://github.com/intigraph/shantytown/commit/e63eb60c728c6583bee2c3094ef12daa1ca50000))

## [0.42.2](https://github.com/intigraph/shantytown/compare/v0.42.1...v0.42.2) (2026-12-11)


### Bug Fixes

* **ephemeral:** record results for jobs without an item ([#1091](https://github.com/intigraph/shantytown/issues/1091)) ([62b0d89](https://github.com/intigraph/shantytown/commit/62b0d893cc907282511501779a4ae7d21050943a))

## [0.42.1](https://github.com/intigraph/shantytown/compare/v0.42.0...v0.42.1) (2026-12-11)


### Bug Fixes

* **ephemeral:** release scratch from retained workspaces ([#1204](https://github.com/intigraph/shantytown/issues/1204)) ([73ecfd5](https://github.com/intigraph/shantytown/commit/73ecfd5abfa72fe316bbd0d749d164434be42a2a))
* **ephemeral:** release tmpdir when workspaces are retained ([73ecfd5](https://github.com/intigraph/shantytown/commit/73ecfd5abfa72fe316bbd0d749d164434be42a2a))

## [0.42.0](https://github.com/intigraph/shantytown/compare/v0.41.3...v0.42.0) (2026-12-11)


### Features

* **history:** bound duplicate transcript and catalog retention ([#1202](https://github.com/intigraph/shantytown/issues/1202)) ([6799f0f](https://github.com/intigraph/shantytown/commit/6799f0fcfba848bd0f742650ca750280dd6ff50a))

## [0.41.3](https://github.com/intigraph/shantytown/compare/v0.41.2...v0.41.3) (2026-12-11)


### Bug Fixes

* **reads:** admit push CI on the bound PR branch and head ([#1196](https://github.com/intigraph/shantytown/issues/1196)) ([53074a0](https://github.com/intigraph/shantytown/commit/53074a05de329af2cb4cb581c32a692ea169a12f))


### Tests

* **prime:** retry the slow-registry CLI check when startup eats the deadline ([#1197](https://github.com/intigraph/shantytown/issues/1197)) ([b9bddb5](https://github.com/intigraph/shantytown/commit/b9bddb5ba6e2baf43944473d78aaec42e7a5f666))

## [0.41.2](https://github.com/intigraph/shantytown/compare/v0.41.1...v0.41.2) (2026-12-11)


### Bug Fixes

* **history:** bound detached worker diagnostic logs ([#1195](https://github.com/intigraph/shantytown/issues/1195)) ([2295cf5](https://github.com/intigraph/shantytown/commit/2295cf50ab7120f2c4fc53e1470ecf4c7eccf5a5))

## [0.41.1](https://github.com/intigraph/shantytown/compare/v0.41.0...v0.41.1) (2026-12-11)


### Bug Fixes

* **attribution:** tag launched tool requests with task and agent ([7142012](https://github.com/intigraph/shantytown/commit/7142012f3f3b3916de2f37b129b40cee8897fc6c))
* **attribution:** tag launched tool requests without breaking job startup ([#1171](https://github.com/intigraph/shantytown/issues/1171)) ([7142012](https://github.com/intigraph/shantytown/commit/7142012f3f3b3916de2f37b129b40cee8897fc6c))
* **cleanup:** reap only provable caches beside held work ([#1193](https://github.com/intigraph/shantytown/issues/1193)) ([8998fa1](https://github.com/intigraph/shantytown/commit/8998fa110b6680b8b11444f7574a3595a08c2952))

## [0.41.0](https://github.com/intigraph/shantytown/compare/v0.40.4...v0.41.0) (2026-12-11)


### Features

* **hygiene:** add repository coverage and unpushed work sweep ([005fe26](https://github.com/intigraph/shantytown/commit/005fe2658e71676fc0dcc3f1c9098f91f21eb6d8))
* **hygiene:** detect repository coverage and unpushed work ([#1188](https://github.com/intigraph/shantytown/issues/1188)) ([005fe26](https://github.com/intigraph/shantytown/commit/005fe2658e71676fc0dcc3f1c9098f91f21eb6d8))

## [0.40.4](https://github.com/intigraph/shantytown/compare/v0.40.3...v0.40.4) (2026-12-11)


### Tests

* **mini:** verify held binding on the spawn plate ([#1187](https://github.com/intigraph/shantytown/issues/1187)) ([e382f61](https://github.com/intigraph/shantytown/commit/e382f612056fbadc7b689d02a02b0d7b88f3a66f))

## [0.40.3](https://github.com/intigraph/shantytown/compare/v0.40.2...v0.40.3) (2026-12-11)


### Bug Fixes

* **ephemeral:** store run results as verified item comments ([#1185](https://github.com/intigraph/shantytown/issues/1185)) ([2cf6fba](https://github.com/intigraph/shantytown/commit/2cf6fbac3aa0952f48983fef4699ebe091e7af29))

## [0.40.2](https://github.com/intigraph/shantytown/compare/v0.40.1...v0.40.2) (2026-12-11)


### Bug Fixes

* **recovery:** use cached exact IDs for main red mints ([#1183](https://github.com/intigraph/shantytown/issues/1183)) ([2c7fafd](https://github.com/intigraph/shantytown/commit/2c7fafd1891df0518204c8f71a2cd8d5fb3607ce))

## [0.40.1](https://github.com/intigraph/shantytown/compare/v0.40.0...v0.40.1) (2026-12-10)


### Bug Fixes

* **tooling:** declare Quipu reconciliation reads ([#1181](https://github.com/intigraph/shantytown/issues/1181)) ([f6b809d](https://github.com/intigraph/shantytown/commit/f6b809d1f0c8d0610bfa42d2adccaaa184ed5a80))

## [0.40.0](https://github.com/intigraph/shantytown/compare/v0.39.1...v0.40.0) (2026-12-10)


### Features

* **dream:** sprint boundary emits one lane report per lead and a compile item ([#1180](https://github.com/intigraph/shantytown/issues/1180)) ([c48159c](https://github.com/intigraph/shantytown/commit/c48159c4757ae787d110b23b096ebd309e9a58ea))


### Bug Fixes

* **delivery:** end custody after runtime replacement ([#1177](https://github.com/intigraph/shantytown/issues/1177)) ([e5a8bd5](https://github.com/intigraph/shantytown/commit/e5a8bd59cf10ec4263ed38034b8e64867d944798))
* **publication:** admit named checksum pins and content-addressed IRIs ([#1176](https://github.com/intigraph/shantytown/issues/1176)) ([4f7a67a](https://github.com/intigraph/shantytown/commit/4f7a67a2a9684b97c0decb668124014d46cb6f30))

## [0.39.1](https://github.com/intigraph/shantytown/compare/v0.39.0...v0.39.1) (2026-12-10)


### Performance Improvements

* **stop:** cache active fields and reset resume delay on revision changes ([#1173](https://github.com/intigraph/shantytown/issues/1173)) ([26a1a41](https://github.com/intigraph/shantytown/commit/26a1a4119b1ba3c70d1317e49699c0b5820e5937))

## [0.39.0](https://github.com/intigraph/shantytown/compare/v0.38.10...v0.39.0) (2026-12-10)


### Features

* **spawn:** preflight deterministic launch failures ([#1169](https://github.com/intigraph/shantytown/issues/1169)) ([09968a8](https://github.com/intigraph/shantytown/commit/09968a8e972169de479f5379881caad70283c0e7))

## [0.38.10](https://github.com/intigraph/shantytown/compare/v0.38.9...v0.38.10) (2026-12-10)


### Bug Fixes

* **economics:** report requested cohorts with explicit coverage ([#1168](https://github.com/intigraph/shantytown/issues/1168)) ([c7e138a](https://github.com/intigraph/shantytown/commit/c7e138ae4027e4718ca6b5452f9e6748d129c431))
* **economics:** retain requested ledger cohorts and expose coverage ([c7e138a](https://github.com/intigraph/shantytown/commit/c7e138ae4027e4718ca6b5452f9e6748d129c431))

## [0.38.9](https://github.com/intigraph/shantytown/compare/v0.38.8...v0.38.9) (2026-12-10)


### Bug Fixes

* **publication:** admit contextual release artifact checksums ([#1166](https://github.com/intigraph/shantytown/issues/1166)) ([0265fd0](https://github.com/intigraph/shantytown/commit/0265fd04ee9dec59329d01e002d113ad8ce8428e))

## [0.38.8](https://github.com/intigraph/shantytown/compare/v0.38.7...v0.38.8) (2026-12-10)


### Bug Fixes

* **inbox:** a counted inbox read never falls back to the unbounded message list ([#1164](https://github.com/intigraph/shantytown/issues/1164)) ([5341685](https://github.com/intigraph/shantytown/commit/53416851c0e7266890d0d7ca0efbe53489c48f21))

## [0.38.7](https://github.com/intigraph/shantytown/compare/v0.38.6...v0.38.7) (2026-12-10)


### Bug Fixes

* **eph:** record delivered work that reported blocked as done with residuals ([#1162](https://github.com/intigraph/shantytown/issues/1162)) ([8fd39ec](https://github.com/intigraph/shantytown/commit/8fd39ece6a9865544618fb4d6a2a91a3669d7b14))

## [0.38.6](https://github.com/intigraph/shantytown/compare/v0.38.5...v0.38.6) (2026-12-10)


### Bug Fixes

* **publication:** admit uv.lock and poetry.lock sha256 hash fields ([#1159](https://github.com/intigraph/shantytown/issues/1159)) ([d5c019d](https://github.com/intigraph/shantytown/commit/d5c019dceeffd4e0339ac389d181e4e688d20828))
* **publish:** a task job's second publish continues on its own draft ([#1158](https://github.com/intigraph/shantytown/issues/1158)) ([7a7c797](https://github.com/intigraph/shantytown/commit/7a7c797fe77bb807216c804bea313b4254e82ef7))
* **spawn:** refuse a task job cut from a red default branch ([#1154](https://github.com/intigraph/shantytown/issues/1154)) ([9bcbe78](https://github.com/intigraph/shantytown/commit/9bcbe78838c4ce23a0329105518dd0525d4ea646))

## [0.38.5](https://github.com/intigraph/shantytown/compare/v0.38.4...v0.38.5) (2026-12-10)


### Bug Fixes

* **spawn:** refuse a task job on a closed, blocked or blocker-gated item ([#1153](https://github.com/intigraph/shantytown/issues/1153)) ([685126c](https://github.com/intigraph/shantytown/commit/685126ce265dcc4297f9d33e497a37f9d919d615))

## [0.38.4](https://github.com/intigraph/shantytown/compare/v0.38.3...v0.38.4) (2026-12-10)


### Bug Fixes

* **jobs:** count the reporting turn in terminal_turns ([#1150](https://github.com/intigraph/shantytown/issues/1150)) ([dc49289](https://github.com/intigraph/shantytown/commit/dc4928967158e65bbdbfd5ca7a5b5c9f9643debf))

## [0.38.3](https://github.com/intigraph/shantytown/compare/v0.38.2...v0.38.3) (2026-12-10)


### Bug Fixes

* **jobs:** read codex job usage from the job's own CODEX_HOME and report coverage ([#1149](https://github.com/intigraph/shantytown/issues/1149)) ([b8c8325](https://github.com/intigraph/shantytown/commit/b8c832571efb899b3807fb26a504847016966db6))

## [0.38.2](https://github.com/intigraph/shantytown/compare/v0.38.1...v0.38.2) (2026-12-09)


### Bug Fixes

* **spawn:** refuse a fresh task job right after a blocked report ([#1147](https://github.com/intigraph/shantytown/issues/1147)) ([de60839](https://github.com/intigraph/shantytown/commit/de608394f55d9bfae12405631533180751029feb))

## [0.38.1](https://github.com/intigraph/shantytown/compare/v0.38.0...v0.38.1) (2026-12-09)


### Documentation

* **ephemeral:** clarify bounded run result delivery ([#1145](https://github.com/intigraph/shantytown/issues/1145)) ([94996ec](https://github.com/intigraph/shantytown/commit/94996ecc000ccf463bcf0d37b77643137f61f390))

## [0.38.0](https://github.com/intigraph/shantytown/compare/v0.37.4...v0.38.0) (2026-12-08)


### Features

* **ephemeral:** support unlimited lifetime and turn limits ([c0144c8](https://github.com/intigraph/shantytown/commit/c0144c8e2d4bd9e64cb6e75f29932e09b4a304e1))
* **ephemeral:** zero means unlimited job lifetime and turn bounds ([#1143](https://github.com/intigraph/shantytown/issues/1143)) ([c0144c8](https://github.com/intigraph/shantytown/commit/c0144c8e2d4bd9e64cb6e75f29932e09b4a304e1))

## [0.37.4](https://github.com/intigraph/shantytown/compare/v0.37.3...v0.37.4) (2026-12-08)


### Bug Fixes

* **publication:** admit Cargo.lock checksum lines ([#1141](https://github.com/intigraph/shantytown/issues/1141)) ([c9fc6fd](https://github.com/intigraph/shantytown/commit/c9fc6fdb858e1ab1a4ca0c5ffa78108125b8cdc7))
* **task:** finalize title, body and draft state on DONE endings ([#1140](https://github.com/intigraph/shantytown/issues/1140)) ([0ea64d5](https://github.com/intigraph/shantytown/commit/0ea64d531211880f11d532cefe62e9c96ade2fa2))

## [0.37.3](https://github.com/intigraph/shantytown/compare/v0.37.2...v0.37.3) (2026-12-08)


### Bug Fixes

* **publication:** skip every configured denylist class on internal targets ([#1138](https://github.com/intigraph/shantytown/issues/1138)) ([64954e0](https://github.com/intigraph/shantytown/commit/64954e0749ea10ad23275ed44d2bafbeb4097be6))

## [0.37.2](https://github.com/intigraph/shantytown/compare/v0.37.1...v0.37.2) (2026-12-08)


### Bug Fixes

* **inbox:** read counted native inbox pages with a compatible fallback ([#1117](https://github.com/intigraph/shantytown/issues/1117)) ([4c97ee4](https://github.com/intigraph/shantytown/commit/4c97ee435e7a8406884b84596f21bc5be81ea481))
* **publication:** admit sha256 test vectors in added lines under tests/ ([0cfbee0](https://github.com/intigraph/shantytown/commit/0cfbee0dc8115c50a41205760382b55649fb3996))
* **publication:** admit sha256 test vectors under tests/ only ([#1136](https://github.com/intigraph/shantytown/issues/1136)) ([0cfbee0](https://github.com/intigraph/shantytown/commit/0cfbee0dc8115c50a41205760382b55649fb3996))

## [0.37.1](https://github.com/intigraph/shantytown/compare/v0.37.0...v0.37.1) (2026-12-08)


### Bug Fixes

* **ephemeral:** end a job's Shuttle run even when its report is cut off ([58c7868](https://github.com/intigraph/shantytown/commit/58c7868b2f4378bcd8b067ef6b129f78deb01782))
* **runs:** persist each signed ending step and finish the run at teardown ([#1134](https://github.com/intigraph/shantytown/issues/1134)) ([58c7868](https://github.com/intigraph/shantytown/commit/58c7868b2f4378bcd8b067ef6b129f78deb01782))

## [0.37.0](https://github.com/intigraph/shantytown/compare/v0.36.0...v0.37.0) (2026-12-08)


### Features

* **tend:** recover stranded mini stores (merge, or hold and report) ([#1129](https://github.com/intigraph/shantytown/issues/1129)) ([f28ce10](https://github.com/intigraph/shantytown/commit/f28ce104492e898a60ba38ddfd63a55ef1ad8da1))


### Bug Fixes

* **publication:** treat Forgejo repositories as internal unless configured public ([#1130](https://github.com/intigraph/shantytown/issues/1130)) ([4afb91a](https://github.com/intigraph/shantytown/commit/4afb91aca6c25910ec37353c4e39f23789a3f593))
* **publication:** treat Forgejo repositories as internal unless declared public ([4afb91a](https://github.com/intigraph/shantytown/commit/4afb91aca6c25910ec37353c4e39f23789a3f593))

## [0.36.0](https://github.com/intigraph/shantytown/compare/v0.35.2...v0.36.0) (2026-12-08)


### Features

* **dream:** queue next-sprint proposals at lead stops ([#1125](https://github.com/intigraph/shantytown/issues/1125)) ([553b3db](https://github.com/intigraph/shantytown/commit/553b3db2595a42b0c5207a2b88e501d639681272))


### Bug Fixes

* **spawn:** start fresh when a resumed draft PR has already landed ([#1126](https://github.com/intigraph/shantytown/issues/1126)) ([b3336a9](https://github.com/intigraph/shantytown/commit/b3336a9c55764f6d926b6922b6dfd35df0a96cde))

## [0.35.2](https://github.com/intigraph/shantytown/compare/v0.35.1...v0.35.2) (2026-12-07)


### Bug Fixes

* **ephemeral:** size the delivery capture to the job so long Claude jobs are seen ([#1123](https://github.com/intigraph/shantytown/issues/1123)) ([6f26ef5](https://github.com/intigraph/shantytown/commit/6f26ef58555a7d82667a93a1be3303dd84978d98))

## [0.35.1](https://github.com/intigraph/shantytown/compare/v0.35.0...v0.35.1) (2026-12-07)


### Bug Fixes

* **ci:** bind Forgejo reads to repository and current head ([#1120](https://github.com/intigraph/shantytown/issues/1120)) ([d454f60](https://github.com/intigraph/shantytown/commit/d454f60dd9d13c45df3c9a53a5387301a7427368))
* **landing:** clarify conflict repair and bind attended approvals ([#1119](https://github.com/intigraph/shantytown/issues/1119)) ([40c4277](https://github.com/intigraph/shantytown/commit/40c42778ac6860bd240d2f1ab137ba6dd13e7779))


### Tests

* **codex:** capture hung readiness process from parent ([#1118](https://github.com/intigraph/shantytown/issues/1118)) ([22fcf6f](https://github.com/intigraph/shantytown/commit/22fcf6f953f1840a46d57887895ada9428b764cb))

## [0.35.0](https://github.com/intigraph/shantytown/compare/v0.34.0...v0.35.0) (2026-12-07)


### Features

* **dispatch:** mini-Quipu lifecycle for ephemeral jobs, default off ([#1111](https://github.com/intigraph/shantytown/issues/1111)) ([6a887a4](https://github.com/intigraph/shantytown/commit/6a887a4487164937fb1641cae975f7dc0aa174e4))


### Bug Fixes

* **governance:** count active spawn bindings as tracked work ([af3f33c](https://github.com/intigraph/shantytown/commit/af3f33c0cff44107aff1998b4720062e02694f0c))
* **governance:** recognize spawn-bound work in tracking checks ([#1042](https://github.com/intigraph/shantytown/issues/1042)) ([af3f33c](https://github.com/intigraph/shantytown/commit/af3f33c0cff44107aff1998b4720062e02694f0c))
* **publication:** deliver declared job credentials at controller finish ([#1108](https://github.com/intigraph/shantytown/issues/1108)) ([845ff7e](https://github.com/intigraph/shantytown/commit/845ff7e04d94988ef835d9b5227ba3e423ada612))
* **publication:** separate visibility hygiene from credential checks ([#1116](https://github.com/intigraph/shantytown/issues/1116)) ([7d75abd](https://github.com/intigraph/shantytown/commit/7d75abdf3f5df0bf90cf86f4f9213d206972650b))
* **publish:** resolve job branches with slashes in the GitHub preflight ([#1112](https://github.com/intigraph/shantytown/issues/1112)) ([4dc5423](https://github.com/intigraph/shantytown/commit/4dc542328ad296b674ebe338aeb7ed51ea1dd83e))
* **spawn:** prove PR head binding from repository identity ([#1115](https://github.com/intigraph/shantytown/issues/1115)) ([6e070f5](https://github.com/intigraph/shantytown/commit/6e070f5b817c88ea5a9534a9e6e2796ffb8fb216))
* **workflow:** refuse ambiguous latest focus observations ([#1059](https://github.com/intigraph/shantytown/issues/1059)) ([ccfe03a](https://github.com/intigraph/shantytown/commit/ccfe03a3bbe589c9cb73acf44a3af2115a93fc25))


### Tests

* **deadlines:** assert bounded waits and process cleanup ([#1114](https://github.com/intigraph/shantytown/issues/1114)) ([5b362ec](https://github.com/intigraph/shantytown/commit/5b362ecee0c5db267a08c771e64bfc56e70aecd3))

## [0.34.0](https://github.com/intigraph/shantytown/compare/v0.33.3...v0.34.0) (2026-12-07)


### Features

* **ci:** admit PR-bound Forgejo run and log reads ([#1105](https://github.com/intigraph/shantytown/issues/1105)) ([cd370ba](https://github.com/intigraph/shantytown/commit/cd370baa9574e9979029ab7679f2de0286c7e778))


### Bug Fixes

* **publication:** retain task binding and native forge adapters ([#1109](https://github.com/intigraph/shantytown/issues/1109)) ([6f5b817](https://github.com/intigraph/shantytown/commit/6f5b81772bf2a5acdf76340500061d4ca24fb6cd))

## [0.33.3](https://github.com/intigraph/shantytown/compare/v0.33.2...v0.33.3) (2026-12-07)


### Bug Fixes

* **publication:** honor declared Forgejo origin aliases ([#1104](https://github.com/intigraph/shantytown/issues/1104)) ([b616350](https://github.com/intigraph/shantytown/commit/b616350e9903b7769f8c595e6b858a286a83c724))
* **publication:** preserve refusals with a read-only controller ([#1103](https://github.com/intigraph/shantytown/issues/1103)) ([88eed01](https://github.com/intigraph/shantytown/commit/88eed01c0c1580c8e37b1e5a10082d70de7fbd20))


### Performance Improvements

* **tend:** reuse bounded candidate reads within one pass ([#1099](https://github.com/intigraph/shantytown/issues/1099)) ([8e54c49](https://github.com/intigraph/shantytown/commit/8e54c494c087727c89d7928c08dedd6a6068bf5f))
* **tend:** reuse identical bounded candidate reads within a pass ([8e54c49](https://github.com/intigraph/shantytown/commit/8e54c494c087727c89d7928c08dedd6a6068bf5f))

## [0.33.2](https://github.com/intigraph/shantytown/compare/v0.33.1...v0.33.2) (2026-12-07)


### Bug Fixes

* **cleanup:** preserve unpublished workspace work and expose alerts ([#1097](https://github.com/intigraph/shantytown/issues/1097)) ([7a57d07](https://github.com/intigraph/shantytown/commit/7a57d07b2443dab9021fa2d5c26b24d8aa47e292))

## [0.33.1](https://github.com/intigraph/shantytown/compare/v0.33.0...v0.33.1) (2026-12-07)


### Bug Fixes

* **spawn:** route PR jobs through their configured forge ([#1095](https://github.com/intigraph/shantytown/issues/1095)) ([4763f44](https://github.com/intigraph/shantytown/commit/4763f44dc85c8705808f42b62e58abd2e7049cf4))

## [0.33.0](https://github.com/intigraph/shantytown/compare/v0.32.0...v0.33.0) (2026-12-07)


### Features

* **jobs:** capture terminal observations and report delivery outcomes ([e6271a0](https://github.com/intigraph/shantytown/commit/e6271a0acef5498beb625cbfbc3cfc8272146f67))
* **jobs:** record terminal observations and delivery outcomes ([#1090](https://github.com/intigraph/shantytown/issues/1090)) ([e6271a0](https://github.com/intigraph/shantytown/commit/e6271a0acef5498beb625cbfbc3cfc8272146f67))


### Bug Fixes

* **cli:** reuse one exact roster per anchor and start invocation ([#1087](https://github.com/intigraph/shantytown/issues/1087)) ([85570f2](https://github.com/intigraph/shantytown/commit/85570f26855482b44bd0a3be7c39a9fb97411710))
* **publication:** allow binary assets and workflow checksum pins ([#1092](https://github.com/intigraph/shantytown/issues/1092)) ([66db891](https://github.com/intigraph/shantytown/commit/66db891073281fb5935c8b29cca60ff53492fddc))
* **validation:** prepare repository dependencies before checks ([#1085](https://github.com/intigraph/shantytown/issues/1085)) ([1723cab](https://github.com/intigraph/shantytown/commit/1723cabab847b48511b8082061013e4d0b24b17b))


### Tests

* **advisory:** handle descendant reaping during procfs reads ([#1083](https://github.com/intigraph/shantytown/issues/1083)) ([d079d5e](https://github.com/intigraph/shantytown/commit/d079d5e69dc852ed886fb07f22dc0b6155afc69d))

## [0.32.0](https://github.com/intigraph/shantytown/compare/v0.31.1...v0.32.0) (2026-12-06)


### Features

* **ranking:** report epic focus and off-focus work ([#1078](https://github.com/intigraph/shantytown/issues/1078)) ([560f98c](https://github.com/intigraph/shantytown/commit/560f98c2be7f80b3d1e38dc9380953f9e75e539c))
* **tend:** track action handoffs and notify stalled holders ([#1079](https://github.com/intigraph/shantytown/issues/1079)) ([5295e83](https://github.com/intigraph/shantytown/commit/5295e836c415f979e6bc7b17a743b71c054bd738))


### Bug Fixes

* **publication:** scan only branch messages and added hunks ([#1075](https://github.com/intigraph/shantytown/issues/1075)) ([b6a340f](https://github.com/intigraph/shantytown/commit/b6a340f0f03fe9f0c95a29b79972d07de3662f51))
* **ranking:** bound epic focus summaries and expose unmarked paths ([#1081](https://github.com/intigraph/shantytown/issues/1081)) ([567f3fc](https://github.com/intigraph/shantytown/commit/567f3fccbe887c8f29ad9a7932fc199b7b72425d))
* **seeds:** stop list fan-out after incomplete reads ([#1082](https://github.com/intigraph/shantytown/issues/1082)) ([c364602](https://github.com/intigraph/shantytown/commit/c364602018ccff55691384d833699a8dd5f2a718))
* verify repository pendant on publication completion ([#1077](https://github.com/intigraph/shantytown/issues/1077)) ([22f9afa](https://github.com/intigraph/shantytown/commit/22f9afab69667bb90dd3cacbf91e2a3069f9f232))


### Performance Improvements

* **ci:** bound test runtime and parallelize isolated suite passes ([#1032](https://github.com/intigraph/shantytown/issues/1032)) ([34acc61](https://github.com/intigraph/shantytown/commit/34acc61db070f3fc0a1bee8e16bc5b392d1852c6))
* **status:** batch exact landing proof reads ([#1076](https://github.com/intigraph/shantytown/issues/1076)) ([b5fab34](https://github.com/intigraph/shantytown/commit/b5fab34b17b88b1d586ad606f5702825ca9b8cb7))

## [0.31.1](https://github.com/intigraph/shantytown/compare/v0.31.0...v0.31.1) (2026-12-06)


### Bug Fixes

* **lifecycle:** recruit pinned reviews when merge admission needs approval ([#1072](https://github.com/intigraph/shantytown/issues/1072)) ([a1b1a5a](https://github.com/intigraph/shantytown/commit/a1b1a5aa7385c641d7917c84be6c323e88b9e431))

## [0.31.0](https://github.com/intigraph/shantytown/compare/v0.30.0...v0.31.0) (2026-12-06)


### Features

* **lint:** support a numeric name lint baseline ([#1069](https://github.com/intigraph/shantytown/issues/1069)) ([15e08a1](https://github.com/intigraph/shantytown/commit/15e08a151fbd09ce340ae4e7b76031da54b6315d))


### Documentation

* **dispatch:** design per-agent mini lifecycle ([#1070](https://github.com/intigraph/shantytown/issues/1070)) ([425c37f](https://github.com/intigraph/shantytown/commit/425c37faae522e8e17b6b35857e84238a19362dc))

## [0.30.0](https://github.com/intigraph/shantytown/compare/v0.29.7...v0.30.0) (2026-12-06)


### Features

* **inbox:** finish drained legacy inbox reads ([#1065](https://github.com/intigraph/shantytown/issues/1065)) ([fda7e9d](https://github.com/intigraph/shantytown/commit/fda7e9d1ec937491e0625dac67418614d62503fb))

## [0.29.7](https://github.com/intigraph/shantytown/compare/v0.29.6...v0.29.7) (2026-12-06)


### Bug Fixes

* **launch:** use installed credential introducer from target checkouts ([#1064](https://github.com/intigraph/shantytown/issues/1064)) ([c706e8b](https://github.com/intigraph/shantytown/commit/c706e8bb16708333a7365e8cbfe24496c8ee9c79))

## [0.29.6](https://github.com/intigraph/shantytown/compare/v0.29.5...v0.29.6) (2026-12-05)


### Bug Fixes

* **capacity:** warn on full plates and remove assignment locks ([#1045](https://github.com/intigraph/shantytown/issues/1045)) ([92699a8](https://github.com/intigraph/shantytown/commit/92699a83bfc0b5008c3a961a26cba70ad8e3624b))
* **cleanup:** identify the exact systemd user supervisor ([#1057](https://github.com/intigraph/shantytown/issues/1057)) ([72b045f](https://github.com/intigraph/shantytown/commit/72b045f46953c8630bc50044ccbfe3cee1aa4502))
* **cleanup:** ignore unidentifiable owned processes without known use ([#1061](https://github.com/intigraph/shantytown/issues/1061)) ([e886f2b](https://github.com/intigraph/shantytown/commit/e886f2b7b7aaf816fce10c91424e24f6bfc6437c))
* **cleanup:** inspect only executor-owned processes ([#1052](https://github.com/intigraph/shantytown/issues/1052)) ([b54733f](https://github.com/intigraph/shantytown/commit/b54733f119eee8749b06e92f43639eebab81293c))
* **ephemeral:** retain prompt lengths on unverified startup ([#1055](https://github.com/intigraph/shantytown/issues/1055)) ([e95f7f6](https://github.com/intigraph/shantytown/commit/e95f7f61c86a1b1e1ab04f87effc3a9c172d9524))
* **hooks:** resolve ephemeral job settings from launch profiles ([#1051](https://github.com/intigraph/shantytown/issues/1051)) ([10f6f18](https://github.com/intigraph/shantytown/commit/10f6f18ebb913bcfc8860319f8f8ed74368063a6))
* **jobs:** report reproduced baseline failures as done ([#1060](https://github.com/intigraph/shantytown/issues/1060)) ([3ad161a](https://github.com/intigraph/shantytown/commit/3ad161a127cef9e233543198cc3325550a649366))
* **publication:** derive Forgejo receipt links from bound origin ([#1053](https://github.com/intigraph/shantytown/issues/1053)) ([cc72929](https://github.com/intigraph/shantytown/commit/cc72929b7d903abf95ee9a68f7e555ac6bc988df))
* **reap:** retain verified kit stash bundles before job tree removal ([#1050](https://github.com/intigraph/shantytown/issues/1050)) ([978685c](https://github.com/intigraph/shantytown/commit/978685c31787eaf513971a53f922231f1bc3dd15))
* **review:** exempt verified documentation changes from approval ([#1056](https://github.com/intigraph/shantytown/issues/1056)) ([bce193a](https://github.com/intigraph/shantytown/commit/bce193ac2399f12606479d08e47b5d61a7a60701))
* **worktree:** check out approved PR heads before provisioning ([#1058](https://github.com/intigraph/shantytown/issues/1058)) ([aca43d0](https://github.com/intigraph/shantytown/commit/aca43d0848db982554e4d2e5af03f4fe94d22925))

## [0.29.5](https://github.com/intigraph/shantytown/compare/v0.29.4...v0.29.5) (2026-12-05)


### Tests

* **ephemeral:** cover emitted Codex turn budget routing ([#1046](https://github.com/intigraph/shantytown/issues/1046)) ([aa9608a](https://github.com/intigraph/shantytown/commit/aa9608ade5b14d8117f4da8ae8de6260c94b8d89))

## [0.29.4](https://github.com/intigraph/shantytown/compare/v0.29.3...v0.29.4) (2026-12-05)


### Bug Fixes

* **auth:** resolve delivered host credential for crew PRs ([46c7002](https://github.com/intigraph/shantytown/commit/46c7002d5b2bf25de4e87038a56a2848ab2f3aef))
* **auth:** use the delivered shared credential for crew PRs ([#1040](https://github.com/intigraph/shantytown/issues/1040)) ([46c7002](https://github.com/intigraph/shantytown/commit/46c7002d5b2bf25de4e87038a56a2848ab2f3aef))
* **publication:** verify source branches and finish refused reports ([#1039](https://github.com/intigraph/shantytown/issues/1039)) ([6420c4f](https://github.com/intigraph/shantytown/commit/6420c4f8c7ae57e26f095c988de6a03d854fb4c7))
* **publication:** verify source branches without stranding job finalization ([6420c4f](https://github.com/intigraph/shantytown/commit/6420c4f8c7ae57e26f095c988de6a03d854fb4c7))

## [0.29.3](https://github.com/intigraph/shantytown/compare/v0.29.2...v0.29.3) (2026-12-05)


### Bug Fixes

* **ephemeral:** grant the owner's lock directory, not the lock file ([#1037](https://github.com/intigraph/shantytown/issues/1037)) ([0639eb7](https://github.com/intigraph/shantytown/commit/0639eb702238ad5efd31d09ff0343b605097db06))

## [0.29.2](https://github.com/intigraph/shantytown/compare/v0.29.1...v0.29.2) (2026-12-05)


### Bug Fixes

* **ci:** keep large run discovery within metadata bounds ([#1035](https://github.com/intigraph/shantytown/issues/1035)) ([2c5381e](https://github.com/intigraph/shantytown/commit/2c5381e960c8b9e8815c4266c75ec67847d18f97))

## [0.29.1](https://github.com/intigraph/shantytown/compare/v0.29.0...v0.29.1) (2026-12-05)


### Bug Fixes

* **codex:** frame startup paste before separate submission ([#1029](https://github.com/intigraph/shantytown/issues/1029)) ([4fbdaf4](https://github.com/intigraph/shantytown/commit/4fbdaf45a9605be33cf72cd9eab2f21d7fb91586))
* **jobs:** compare pytest failures against the merge base ([#1027](https://github.com/intigraph/shantytown/issues/1027)) ([9e88b7d](https://github.com/intigraph/shantytown/commit/9e88b7d5ce0a91c6784a1f07a59de5f836029000))
* **publication:** reconcile verified PR creation and pushes ([#1030](https://github.com/intigraph/shantytown/issues/1030)) ([b9f85f0](https://github.com/intigraph/shantytown/commit/b9f85f02575af1aaf24b6605b7d6cffbd98b25e6))
* **spawn:** adopt the open PR linked from a task item ([#1028](https://github.com/intigraph/shantytown/issues/1028)) ([f7b7b72](https://github.com/intigraph/shantytown/commit/f7b7b7253cefe97da1b8cfbcd1c2ad21f68614db))
* **triage:** preserve repairs and stop terminal refusal retries ([#1026](https://github.com/intigraph/shantytown/issues/1026)) ([0b09a9d](https://github.com/intigraph/shantytown/commit/0b09a9d41104e9983ffd50dfd53cd13d47fe0869))

## [0.29.0](https://github.com/intigraph/shantytown/compare/v0.28.0...v0.29.0) (2026-12-04)


### Features

* **lifecycle:** mark workflow heads awaiting lead approval ([#1022](https://github.com/intigraph/shantytown/issues/1022)) ([3c0cf61](https://github.com/intigraph/shantytown/commit/3c0cf61800f6df6ac60fb912957a0e82bb644900))


### Bug Fixes

* **admission:** bound remote lock holds and refuse expired launches ([#1018](https://github.com/intigraph/shantytown/issues/1018)) ([88b4146](https://github.com/intigraph/shantytown/commit/88b4146c29c09de59665e441a5f615bb7dd95012))
* **ephemeral:** bound Rust job parallelism defaults ([#1020](https://github.com/intigraph/shantytown/issues/1020)) ([7154767](https://github.com/intigraph/shantytown/commit/715476731fddf310ec622bcf16f1381e9e7c2311))
* **ephemeral:** route job ssh through owned configuration ([#1023](https://github.com/intigraph/shantytown/issues/1023)) ([e7bbb9b](https://github.com/intigraph/shantytown/commit/e7bbb9b866712d72ff6b66ba28c1ce13da674be3))
* **forgejo:** resolve preflight branch heads through branches API ([#1015](https://github.com/intigraph/shantytown/issues/1015)) ([84dc07c](https://github.com/intigraph/shantytown/commit/84dc07ce3eba3cd2015ef52a19a4608c41ad689b))
* **forge:** use provider-neutral messages and configured dispatch ([#1014](https://github.com/intigraph/shantytown/issues/1014)) ([1d7437d](https://github.com/intigraph/shantytown/commit/1d7437df2b812db5ee8a15c54aaf333725ed8a03))
* **haul:** freeze configured item identifiers without item writes ([#1017](https://github.com/intigraph/shantytown/issues/1017)) ([f32b88c](https://github.com/intigraph/shantytown/commit/f32b88c2f9488962f85d7bc08948e8c1117f76b5))
* **inbox:** preserve remote nudge refusal reasons ([#1021](https://github.com/intigraph/shantytown/issues/1021)) ([78e7495](https://github.com/intigraph/shantytown/commit/78e74954c262919e1b53b4294a834687e9d76821))
* **lifecycle:** match slow triage launches beyond admission ([#1012](https://github.com/intigraph/shantytown/issues/1012)) ([657a8c7](https://github.com/intigraph/shantytown/commit/657a8c77fa9bb7325c875877d81b54afebad274c))
* **repo:** verify Forgejo PR creation through remote readback ([#1024](https://github.com/intigraph/shantytown/issues/1024)) ([7278a1a](https://github.com/intigraph/shantytown/commit/7278a1a56c830ff66ef3372846429f1b869a6513))
* **runtime:** support per-agent operator prompt capture ([#1019](https://github.com/intigraph/shantytown/issues/1019)) ([6cc4afe](https://github.com/intigraph/shantytown/commit/6cc4afe26370f3b9a4adf5a589fa8d20de8f9efd))
* **sandbox:** allow declared committed skill generator output ([#1025](https://github.com/intigraph/shantytown/issues/1025)) ([29f54d0](https://github.com/intigraph/shantytown/commit/29f54d065b6e03ee81705c1c16d1257bc5502331))
* **workflow:** admit compat managers with unverified receipts ([#1013](https://github.com/intigraph/shantytown/issues/1013)) ([035d4f9](https://github.com/intigraph/shantytown/commit/035d4f9abc0b015eaf8c0bac903ed88fcc457002))

## [0.28.0](https://github.com/intigraph/shantytown/compare/v0.27.2...v0.28.0) (2026-12-04)


### Features

* **ephemeral:** support configurable agent name lists ([#982](https://github.com/intigraph/shantytown/issues/982)) ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **lifecycle:** add attended workflow approval command ([#1008](https://github.com/intigraph/shantytown/issues/1008)) ([48ec53d](https://github.com/intigraph/shantytown/commit/48ec53d3e7843982e7c439cf248f6efd68a43d12))


### Bug Fixes

* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **job-reads:** retry transient CI discovery transport failures ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **jobs:** scope signing preflight guidance to deployment actions ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **jobs:** scope signing preflight guidance to deployment actions ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **jobs:** scope signing preflight guidance to deployment actions ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **jobs:** scope signing preflight guidance to deployment actions ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **jobs:** scope signing preflight guidance to deployment actions ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **jobs:** scope signing preflight guidance to deployment actions ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **jobs:** scope signing preflight guidance to deployment actions ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **jobs:** scope signing preflight guidance to deployment actions ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **jobs:** scope signing preflight guidance to deployment actions ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **jobs:** scope signing preflight guidance to deployment actions ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **jobs:** scope signing preflight guidance to deployment actions ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **knowledge:** derive source digests in existing CI checks ([#1006](https://github.com/intigraph/shantytown/issues/1006)) ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **launch:** replace wrapper shells with the agent ([#1007](https://github.com/intigraph/shantytown/issues/1007)) ([f3342f4](https://github.com/intigraph/shantytown/commit/f3342f410ff7b226f886564e590c816037cb83c0))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([2a8acf4](https://github.com/intigraph/shantytown/commit/2a8acf44c42edff39a0007501926d10fb98fd55d))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))
* **seeds:** accept native lanes and degrade unreadable lane values ([8fa79b1](https://github.com/intigraph/shantytown/commit/8fa79b19dcb02f0c09ed834b32586ab92c828383))


### Documentation

* **config:** use neutral deployment examples and credential names ([#1001](https://github.com/intigraph/shantytown/issues/1001)) ([8c61019](https://github.com/intigraph/shantytown/commit/8c6101962bacb56c149df29f68586d387aaaf485))

## [0.27.2](https://github.com/intigraph/shantytown/compare/v0.27.1...v0.27.2) (2026-12-04)


### Bug Fixes

* **job-reads:** retry transient CI discovery transport failures ([7f74f08](https://github.com/intigraph/shantytown/commit/7f74f08fe0689f70cf82c3cc0a17f1dd8eadc576))
* **job-reads:** retry transient CI discovery transport failures ([7f74f08](https://github.com/intigraph/shantytown/commit/7f74f08fe0689f70cf82c3cc0a17f1dd8eadc576))
* **launch:** resolve job forge credentials before isolation ([#996](https://github.com/intigraph/shantytown/issues/996)) ([7f74f08](https://github.com/intigraph/shantytown/commit/7f74f08fe0689f70cf82c3cc0a17f1dd8eadc576))
* **lifecycle:** reoffer failed triage within shared retry cap ([#1002](https://github.com/intigraph/shantytown/issues/1002)) ([4183072](https://github.com/intigraph/shantytown/commit/4183072f74771994cf5d8495d73ee83d8cd60aa1))
* **seeds:** accept native lanes and degrade unreadable lane values ([7f74f08](https://github.com/intigraph/shantytown/commit/7f74f08fe0689f70cf82c3cc0a17f1dd8eadc576))
* **seeds:** accept native lanes and degrade unreadable lane values ([7f74f08](https://github.com/intigraph/shantytown/commit/7f74f08fe0689f70cf82c3cc0a17f1dd8eadc576))

## [0.27.1](https://github.com/intigraph/shantytown/compare/v0.27.0...v0.27.1) (2026-12-04)


### Bug Fixes

* **job-reads:** retry transient CI discovery transport failures ([43fad97](https://github.com/intigraph/shantytown/commit/43fad971a8bf11ea14c0b7e7f2886dd744e99665))
* **launch:** preserve foreground agents through credential wrappers ([#998](https://github.com/intigraph/shantytown/issues/998)) ([43fad97](https://github.com/intigraph/shantytown/commit/43fad971a8bf11ea14c0b7e7f2886dd744e99665))
* **lifecycle:** reoffer blocked triage after fresh discovery ([#999](https://github.com/intigraph/shantytown/issues/999)) ([ae79914](https://github.com/intigraph/shantytown/commit/ae799144a38de05208b26e1701dc07565b04bdc8))
* **queue:** apply critical placement to lifecycle auto-merge ([#995](https://github.com/intigraph/shantytown/issues/995)) ([2070c84](https://github.com/intigraph/shantytown/commit/2070c84c0c0b64124930c86b41b1198ba2a13b0b))
* **seeds:** accept native lanes and degrade unreadable lane values ([43fad97](https://github.com/intigraph/shantytown/commit/43fad971a8bf11ea14c0b7e7f2886dd744e99665))

## [0.27.0](https://github.com/intigraph/shantytown/compare/v0.26.6...v0.27.0) (2026-12-04)


### Features

* **auth:** scope self-hosted forge credentials to ephemeral jobs ([#971](https://github.com/intigraph/shantytown/issues/971)) ([5431f2d](https://github.com/intigraph/shantytown/commit/5431f2d928ae5c5bc0a13e4e7f3b630d17175a38))
* **jobs:** resolve recruitment defaults from AgentType profiles ([#967](https://github.com/intigraph/shantytown/issues/967)) ([934622e](https://github.com/intigraph/shantytown/commit/934622eaae85e5ddce86fc84d0f1fbf4644ce8fb))
* **queue:** enqueue critical work at the front of the merge queue ([#991](https://github.com/intigraph/shantytown/issues/991)) ([d48ca05](https://github.com/intigraph/shantytown/commit/d48ca05f3d2abcb3ec86637a3ebe918c77cb6342))


### Bug Fixes

* **auto-merge:** disarm held pull requests before admission ([#973](https://github.com/intigraph/shantytown/issues/973)) ([1f02372](https://github.com/intigraph/shantytown/commit/1f023725a0666a2782df60a1477f4783f9e13a34))
* **capture:** recognize machine envelopes and preview historical corrections ([#969](https://github.com/intigraph/shantytown/issues/969)) ([c89f5b3](https://github.com/intigraph/shantytown/commit/c89f5b30322bce010ba4a2c9881d3803848cd160))
* **ephemeral:** defer publication bookkeeping to the supervisor ([#987](https://github.com/intigraph/shantytown/issues/987)) ([f358779](https://github.com/intigraph/shantytown/commit/f358779616ae58fb76b24f3ef3e6850247425257))
* **jobs:** scope deployment preflight to deploy actions, not source-only work ([#985](https://github.com/intigraph/shantytown/issues/985)) ([f34f445](https://github.com/intigraph/shantytown/commit/f34f445c4ef07fbe81fb3531e327829d4e652a25))
* **jobs:** scope signing preflight guidance to deployment actions ([f34f445](https://github.com/intigraph/shantytown/commit/f34f445c4ef07fbe81fb3531e327829d4e652a25))
* **launch:** keep credential helper failures from stopping jobs ([#980](https://github.com/intigraph/shantytown/issues/980)) ([989d686](https://github.com/intigraph/shantytown/commit/989d686c1c6eb0324bbf07fd650de4c5bc3efb66))
* **preflight:** admit inventoried provisioning artifacts ([#974](https://github.com/intigraph/shantytown/issues/974)) ([3530d60](https://github.com/intigraph/shantytown/commit/3530d6008b2611234673cb3911ace041b15be707))
* **publication:** configure deployment text denylist ([#979](https://github.com/intigraph/shantytown/issues/979)) ([8df24e8](https://github.com/intigraph/shantytown/commit/8df24e8386e4125ded6ae57b0e1fc0975f45912f))
* **reap:** release verified pushed job worktrees and ledger orphans ([#990](https://github.com/intigraph/shantytown/issues/990)) ([d64c805](https://github.com/intigraph/shantytown/commit/d64c80561a036f3e0ebe145b3b6a70b751f98782))
* **seeds:** accept native lanes and degrade unreadable lane values ([989d686](https://github.com/intigraph/shantytown/commit/989d686c1c6eb0324bbf07fd650de4c5bc3efb66))
* **seeds:** accept native lanes and degrade unreadable lane values ([44333f7](https://github.com/intigraph/shantytown/commit/44333f7faaf772bb503b5338efe713e685e59c4a))
* **seeds:** accept native lanes and preserve reads with unknown lanes ([#983](https://github.com/intigraph/shantytown/issues/983)) ([44333f7](https://github.com/intigraph/shantytown/commit/44333f7faaf772bb503b5338efe713e685e59c4a))
* **seeds:** retain historical comment witnesses ([#970](https://github.com/intigraph/shantytown/issues/970)) ([86c0b3d](https://github.com/intigraph/shantytown/commit/86c0b3dbec8ca14418d9dacb1382e81bcf737efc))
* **triage:** honor verified publication during recovery ([#986](https://github.com/intigraph/shantytown/issues/986)) ([109fe3a](https://github.com/intigraph/shantytown/commit/109fe3af5c90f4387b85955de0676bb25fe3e634))
* **triage:** recover leased PR commits before blocked reports ([#976](https://github.com/intigraph/shantytown/issues/976)) ([da6ffb1](https://github.com/intigraph/shantytown/commit/da6ffb1fd8ef1c9ef0b6332ef8c885dcd6904695))


### Code Refactoring

* **config:** make deployment defaults and credential references neutral ([#975](https://github.com/intigraph/shantytown/issues/975)) ([f3a1657](https://github.com/intigraph/shantytown/commit/f3a1657ebec99c8fcaeb1ebdcd7d0503fdac25d7))


### Tests

* **preflight:** ignore symlink access time in scratch checks ([#992](https://github.com/intigraph/shantytown/issues/992)) ([b643dfd](https://github.com/intigraph/shantytown/commit/b643dfdab6a155d3c394b91ceb2d32c8e878d49e))

## [0.26.6](https://github.com/intigraph/shantytown/compare/v0.26.5...v0.26.6) (2026-12-03)


### Bug Fixes

* **publication:** keep task identifiers out of public PR guidance ([#966](https://github.com/intigraph/shantytown/issues/966)) ([6150a1f](https://github.com/intigraph/shantytown/commit/6150a1f759ad0a27735816e0ff162668be6ccede))

## [0.26.5](https://github.com/intigraph/shantytown/compare/v0.26.4...v0.26.5) (2026-12-03)


### Bug Fixes

* **ephemeral:** resolve private PR items and pin task jobs to the event head ([#964](https://github.com/intigraph/shantytown/issues/964)) ([7acb7e7](https://github.com/intigraph/shantytown/commit/7acb7e7428d37ad7b042366ae36b89f11c5a2488))
* **ephemeral:** resolve private PR items and retain task event heads ([7acb7e7](https://github.com/intigraph/shantytown/commit/7acb7e7428d37ad7b042366ae36b89f11c5a2488))

## [0.26.4](https://github.com/intigraph/shantytown/compare/v0.26.3...v0.26.4) (2026-12-03)


### Bug Fixes

* **ephemeral:** bound Rust build debug artifacts (rebased [#945](https://github.com/intigraph/shantytown/issues/945)) ([#962](https://github.com/intigraph/shantytown/issues/962)) ([d773a56](https://github.com/intigraph/shantytown/commit/d773a5698ff71f10a85f600b7c9d5445f961a06c))
* **ephemeral:** preserve Shuttle runs across ledger updates ([#961](https://github.com/intigraph/shantytown/issues/961)) ([4f53bb3](https://github.com/intigraph/shantytown/commit/4f53bb329d58fd6cab7f3d943af09666260b77e9))
* **publication:** refuse internal tokens on public GitHub targets ([#942](https://github.com/intigraph/shantytown/issues/942)) ([36bcd2d](https://github.com/intigraph/shantytown/commit/36bcd2d9d2d7e9258624d0cd9e97b96af0b94744))
* **spawn:** attest settings for every job kind ([#951](https://github.com/intigraph/shantytown/issues/951)) ([ac40bab](https://github.com/intigraph/shantytown/commit/ac40bab18ca49c15dccd3bb56d93561a8dc91322))
* **spawn:** remove the post-provision trust guard re-added by [#940](https://github.com/intigraph/shantytown/issues/940) ([36bcd2d](https://github.com/intigraph/shantytown/commit/36bcd2d9d2d7e9258624d0cd9e97b96af0b94744))
* **triage:** recruit once for latest failing head state ([36bcd2d](https://github.com/intigraph/shantytown/commit/36bcd2d9d2d7e9258624d0cd9e97b96af0b94744))

## [0.26.3](https://github.com/intigraph/shantytown/compare/v0.26.2...v0.26.3) (2026-12-03)


### Bug Fixes

* **job-reads:** admit validated main-red CI bindings ([#959](https://github.com/intigraph/shantytown/issues/959)) ([fe55176](https://github.com/intigraph/shantytown/commit/fe55176c896ffaecbeff8ec1877576eb131201ff))
* **plates:** record anchor and dispatch provenance ([#957](https://github.com/intigraph/shantytown/issues/957)) ([cdd8e86](https://github.com/intigraph/shantytown/commit/cdd8e86693d0e84a8a71db1d353e6b646abf912d))
* **release:** serialize release-please branch updates ([#958](https://github.com/intigraph/shantytown/issues/958)) ([4d8d548](https://github.com/intigraph/shantytown/commit/4d8d5487aa20505c0efa12d9a60fafdb111a1286))
* **spawn:** remove the post-provision trust guard from launch (completes [#950](https://github.com/intigraph/shantytown/issues/950)) ([#956](https://github.com/intigraph/shantytown/issues/956)) ([36460ae](https://github.com/intigraph/shantytown/commit/36460ae443af83c82680e88111c9d361b086ec5c))
* **triage:** deduplicate recruitment from latest failing checks ([#955](https://github.com/intigraph/shantytown/issues/955)) ([c6a9ce7](https://github.com/intigraph/shantytown/commit/c6a9ce760a4263fa48946d56cafa992486541552))
* **triage:** recruit once for latest failing head state ([c6a9ce7](https://github.com/intigraph/shantytown/commit/c6a9ce760a4263fa48946d56cafa992486541552))

## [0.26.2](https://github.com/intigraph/shantytown/compare/v0.26.1...v0.26.2) (2026-12-03)


### Bug Fixes

* **drain:** mint triage items for itemless main reds ([#946](https://github.com/intigraph/shantytown/issues/946)) ([fe16279](https://github.com/intigraph/shantytown/commit/fe16279df060f6a63bedb0d27f18d52a69a02aaf))
* **spawn:** remove the post-provision trust guard re-added by [#940](https://github.com/intigraph/shantytown/issues/940) ([40f3f3d](https://github.com/intigraph/shantytown/commit/40f3f3da4b600058c12384fc47b552292b27b2bb))
* **spawn:** remove the post-provision trust guard that refuses triage jobs ([#950](https://github.com/intigraph/shantytown/issues/950)) ([40f3f3d](https://github.com/intigraph/shantytown/commit/40f3f3da4b600058c12384fc47b552292b27b2bb))

## [0.26.1](https://github.com/intigraph/shantytown/compare/v0.26.0...v0.26.1) (2026-12-03)


### Bug Fixes

* **lifecycle:** refuse PR admission with unreadable hold labels ([#941](https://github.com/intigraph/shantytown/issues/941)) ([4e5ee71](https://github.com/intigraph/shantytown/commit/4e5ee71507007b76e4f2956a885e20382056093f))
* **spawn:** attest task settings before final kit verification ([#940](https://github.com/intigraph/shantytown/issues/940)) ([9b7700f](https://github.com/intigraph/shantytown/commit/9b7700f9bfe6129c55593a622fa4d862cc409a43))

## [0.26.0](https://github.com/intigraph/shantytown/compare/v0.25.2...v0.26.0) (2026-12-03)


### Features

* **spawn:** recruit reviews from pinned workflow runs ([#937](https://github.com/intigraph/shantytown/issues/937)) ([c8af85d](https://github.com/intigraph/shantytown/commit/c8af85d40ef66e9b118c698b57afe5e7eda06799))


### Bug Fixes

* **spawn:** revert post-provisioning kit verification that refuses every job ([#938](https://github.com/intigraph/shantytown/issues/938)) ([70d019c](https://github.com/intigraph/shantytown/commit/70d019cfc80bdaf55ef9d37277b944458fd473a7))

## [0.25.2](https://github.com/intigraph/shantytown/compare/v0.25.1...v0.25.2) (2026-12-02)


### Bug Fixes

* **capture:** preserve machine notices and use public directive terms ([#930](https://github.com/intigraph/shantytown/issues/930)) ([0de1059](https://github.com/intigraph/shantytown/commit/0de1059bc91f415d3984e1388af476d238e5d39e))
* **ephemeral:** resolve and pin source checkouts at queue admission ([#933](https://github.com/intigraph/shantytown/issues/933)) ([59bb2a2](https://github.com/intigraph/shantytown/commit/59bb2a22660f2d757f9467fbae35a8546e035d76))
* **feed:** recover unacknowledged crew serves ([#931](https://github.com/intigraph/shantytown/issues/931)) ([c35b54a](https://github.com/intigraph/shantytown/commit/c35b54a2ba22e5aefa8510ff43892efbaa85e4b8))
* **publication:** route self-hosted forge PRs and retain task push receipts ([#929](https://github.com/intigraph/shantytown/issues/929)) ([89036ed](https://github.com/intigraph/shantytown/commit/89036ed065ab746cb79a05af884d9385d85bb931))
* **spawn:** pin resolved source checkouts in queue tickets ([7381b31](https://github.com/intigraph/shantytown/commit/7381b3198a42a730f6af340bd4dac58f905f97ef))
* **spawn:** pin resolved source checkouts in queue tickets ([59bb2a2](https://github.com/intigraph/shantytown/commit/59bb2a22660f2d757f9467fbae35a8546e035d76))
* **spawn:** verify shadow MCP kit after provisioning ([#932](https://github.com/intigraph/shantytown/issues/932)) ([7381b31](https://github.com/intigraph/shantytown/commit/7381b3198a42a730f6af340bd4dac58f905f97ef))

## [0.25.1](https://github.com/intigraph/shantytown/compare/v0.25.0...v0.25.1) (2026-12-02)


### Bug Fixes

* **ephemeral:** register and recover orphaned job worktrees ([#927](https://github.com/intigraph/shantytown/issues/927)) ([56ba2da](https://github.com/intigraph/shantytown/commit/56ba2dae508856bf2a0f6952eb1ba24e4fc11f49))
* **provision:** preserve tracked harness files in task worktrees ([#926](https://github.com/intigraph/shantytown/issues/926)) ([8a41030](https://github.com/intigraph/shantytown/commit/8a41030e8b2577716c036b0284516614ad621f14))

## [0.25.0](https://github.com/intigraph/shantytown/compare/v0.24.1...v0.25.0) (2026-12-02)


### Features

* **job-reads:** discover bounded CI runs at the exact PR head ([c702b9f](https://github.com/intigraph/shantytown/commit/c702b9fcf0ccac09039d9e1eb3478c2d1adb22a4))
* **job-reads:** discover CI runs for the exact PR head ([#918](https://github.com/intigraph/shantytown/issues/918)) ([c702b9f](https://github.com/intigraph/shantytown/commit/c702b9fcf0ccac09039d9e1eb3478c2d1adb22a4))
* **jobs:** bound reads for own-PR inline review comments and CI run jobs ([#907](https://github.com/intigraph/shantytown/issues/907)) ([fdc9b08](https://github.com/intigraph/shantytown/commit/fdc9b082f4449942cd507fb4eef7d6700727da83))
* **lanes:** define governed crew lane schema and query ([#919](https://github.com/intigraph/shantytown/issues/919)) ([99cfcf2](https://github.com/intigraph/shantytown/commit/99cfcf2c629ae8d55ede3c33a9443fd81b20e6ac))
* **stats:** publish bounded task-order evidence for sandboxed jobs ([#920](https://github.com/intigraph/shantytown/issues/920)) ([edbc758](https://github.com/intigraph/shantytown/commit/edbc7582bf6fd009a068a79a4679b36f91c54576))


### Bug Fixes

* **auto-merge:** never arm a PR that changes workflow definitions ([#923](https://github.com/intigraph/shantytown/issues/923)) ([1b02f42](https://github.com/intigraph/shantytown/commit/1b02f42f33d0df19720a0a564b1787f31fed4df0))
* **ephemeral:** send an automation job's result to the item's live assignee ([#908](https://github.com/intigraph/shantytown/issues/908)) ([b7d394b](https://github.com/intigraph/shantytown/commit/b7d394b0c5f10cf02fd225c435b1286a3026083c))
* **events:** recruit bounded main-red triage tasks ([#902](https://github.com/intigraph/shantytown/issues/902)) ([a8337c5](https://github.com/intigraph/shantytown/commit/a8337c50436d72e10f270cc769fa26258f8535de))
* feed prompt-ready agents despite background shells ([#910](https://github.com/intigraph/shantytown/issues/910)) ([e3c0bf1](https://github.com/intigraph/shantytown/commit/e3c0bf125c982b6dd24f8ac039666a47353f7681))
* **inbox:** read the message body from stdin when it is a lone dash ([#913](https://github.com/intigraph/shantytown/issues/913)) ([a451619](https://github.com/intigraph/shantytown/commit/a45161972ab532eb21f2a970dcc1604adf121e7a))
* **jobs:** continue advisory reads and isolate build caches ([#921](https://github.com/intigraph/shantytown/issues/921)) ([ddf1c1d](https://github.com/intigraph/shantytown/commit/ddf1c1d648b2996e5d011fb52e3c94020b26b8a8))
* preserve controller runtime environment for queued jobs ([#911](https://github.com/intigraph/shantytown/issues/911)) ([1a70aed](https://github.com/intigraph/shantytown/commit/1a70aed6d16076c697dab109ba27d2614232b4a3))
* **quiet-time:** release builds on unreadable media after cooldown ([#924](https://github.com/intigraph/shantytown/issues/924)) ([adb3374](https://github.com/intigraph/shantytown/commit/adb3374629d061b084b712565eada8d311ab02f3))
* **retention:** judge unreadable processes by start time for ended job homes ([#914](https://github.com/intigraph/shantytown/issues/914)) ([15e7b55](https://github.com/intigraph/shantytown/commit/15e7b55210e9142a912290850a74955ce6fd9fbc))
* **review:** gate Quipu auto-arm on serial serving evidence ([#916](https://github.com/intigraph/shantytown/issues/916)) ([38d7bb2](https://github.com/intigraph/shantytown/commit/38d7bb24da4b8b8c84cf63facdc86b12fcb7c5ae))
* **spawn:** queue account capacity waits and drain on slot release ([#922](https://github.com/intigraph/shantytown/issues/922)) ([7eac0e1](https://github.com/intigraph/shantytown/commit/7eac0e125bc608881e1b04cbdf3d677e5d64d8a8))
* **stats:** preserve unknown when task audit store is unreadable ([b91c8bc](https://github.com/intigraph/shantytown/commit/b91c8bcad1df0dd2af322996a5247115e837d75d))
* **stats:** return UNKNOWN for unreadable task-order audits ([#917](https://github.com/intigraph/shantytown/issues/917)) ([b91c8bc](https://github.com/intigraph/shantytown/commit/b91c8bcad1df0dd2af322996a5247115e837d75d))
* wait for Codex launch paste to settle before submission ([#915](https://github.com/intigraph/shantytown/issues/915)) ([eb1dbc0](https://github.com/intigraph/shantytown/commit/eb1dbc0b2988e31eb6e286dff7c9afe4c3b4b85e))
* **workflow:** stop reporting live ephemeral jobs as idle capacity ([#909](https://github.com/intigraph/shantytown/issues/909)) ([c5eefe1](https://github.com/intigraph/shantytown/commit/c5eefe199d009f2a5a08beac8db320e0c075c3ca))

## [0.24.1](https://github.com/intigraph/shantytown/compare/v0.24.0...v0.24.1) (2026-11-30)


### Bug Fixes

* **ephemeral:** admit lead SDK dispatch links during home retirement ([cbe72a2](https://github.com/intigraph/shantytown/commit/cbe72a26caf0578e8371cdeadabe296a6c069ff7))
* **ephemeral:** retire homes with lead-profile SDK links ([#906](https://github.com/intigraph/shantytown/issues/906)) ([cbe72a2](https://github.com/intigraph/shantytown/commit/cbe72a26caf0578e8371cdeadabe296a6c069ff7))
* **ephemeral:** tolerate the protected PAM helper in the Codex home reaper ([#904](https://github.com/intigraph/shantytown/issues/904)) ([59f5e8f](https://github.com/intigraph/shantytown/commit/59f5e8f52b05f2c05874264f640362263868737a))
* **retention:** recognize protected systemd PAM helpers ([59f5e8f](https://github.com/intigraph/shantytown/commit/59f5e8f52b05f2c05874264f640362263868737a))

## [0.24.0](https://github.com/intigraph/shantytown/compare/v0.23.0...v0.24.0) (2026-11-30)


### Features

* **cleanup:** reclaim safe owned storage at lifecycle events ([#899](https://github.com/intigraph/shantytown/issues/899)) ([f1c166a](https://github.com/intigraph/shantytown/commit/f1c166ab9f338b4e73fd7b6210f9e980c97bff5b))
* **ephemeral:** add controller-bound PR and CI log reads ([#876](https://github.com/intigraph/shantytown/issues/876)) ([aa4db18](https://github.com/intigraph/shantytown/commit/aa4db18b87120b98c176463f79585aa554e74945))
* **ephemeral:** per-harness operator JobSpec override (by_harness) ([#890](https://github.com/intigraph/shantytown/issues/890)) ([58550ba](https://github.com/intigraph/shantytown/commit/58550ba82950e002940db8c87d6df3bfc03b2270))
* **ephemeral:** per-repository job bounds ([#887](https://github.com/intigraph/shantytown/issues/887)) ([efbb84d](https://github.com/intigraph/shantytown/commit/efbb84d707612dfca0fa21faa2ae21c0056ad384))
* **ephemeral:** record every guarded-merge gate decision on the job record ([#883](https://github.com/intigraph/shantytown/issues/883)) ([2efb304](https://github.com/intigraph/shantytown/commit/2efb304dfff5a98f94c49cdc1a1c818bc3a31ed8))
* **ephemeral:** recruit triage for old and unhealthy PRs during event drain ([#863](https://github.com/intigraph/shantytown/issues/863)) ([a5adaf9](https://github.com/intigraph/shantytown/commit/a5adaf9209198aa5722fd7257a32385539cdb85d))
* **grants:** observe-only grant resolution, job briefing and st work grant ([#875](https://github.com/intigraph/shantytown/issues/875)) ([f80c784](https://github.com/intigraph/shantytown/commit/f80c784c7c5233bf8a96029915f7666a6d4de90d))
* **incident-task:** admit one task per frozen fix seed ([#873](https://github.com/intigraph/shantytown/issues/873)) ([b145f78](https://github.com/intigraph/shantytown/commit/b145f78b81556220acda7e0171e7c2e6ae79f429))
* **incident:** freeze controller fix scope against execution receipts ([#878](https://github.com/intigraph/shantytown/issues/878)) ([2fd20c3](https://github.com/intigraph/shantytown/commit/2fd20c32d551d625a7042ea6c8e6dc705b28e9a3))
* **plate:** break explicit rank ties with operator directive evidence ([#841](https://github.com/intigraph/shantytown/issues/841)) ([0d3f638](https://github.com/intigraph/shantytown/commit/0d3f638a6f7ae77c0d3ff466c3f98ad684f673f9))
* **queue:** observe dispatch order without refusing ([#872](https://github.com/intigraph/shantytown/issues/872)) ([6334450](https://github.com/intigraph/shantytown/commit/6334450bd08f709605d6f3fb3789644db8736af6))
* resolve pinned job definitions from Quipu behind explicit cutover ([#894](https://github.com/intigraph/shantytown/issues/894)) ([e912600](https://github.com/intigraph/shantytown/commit/e9126001096226a2ef4e7354aacd6781a3e0d987))


### Bug Fixes

* **anchor:** retain ephemeral job seed attribution ([#869](https://github.com/intigraph/shantytown/issues/869)) ([48f20c6](https://github.com/intigraph/shantytown/commit/48f20c6eaf82f0c32221520deefcabfa9f918bbd))
* **auto-merge:** protect Quipu CI classifier authority inputs ([#861](https://github.com/intigraph/shantytown/issues/861)) ([8928709](https://github.com/intigraph/shantytown/commit/892870921dc707910570332ff15044a7468eaf89))
* **codex:** preserve identical standalone current links ([#898](https://github.com/intigraph/shantytown/issues/898)) ([3cde31b](https://github.com/intigraph/shantytown/commit/3cde31bfcef8ddcc24a5c27174e606c1a06f1b60))
* **crew:** count actionable plate assignments and show waits ([#889](https://github.com/intigraph/shantytown/issues/889)) ([21a0d58](https://github.com/intigraph/shantytown/commit/21a0d5897ca8473a378890a20e15ecc574c53ab0))
* **crew:** enforce capacity when releasing external waits ([#895](https://github.com/intigraph/shantytown/issues/895)) ([906ee0c](https://github.com/intigraph/shantytown/commit/906ee0c5d6dc93672ab281f74940c8ca6bb1b04f))
* **cycle:** bound quiet shell waits and preserve refusal advice ([#891](https://github.com/intigraph/shantytown/issues/891)) ([fd98b3c](https://github.com/intigraph/shantytown/commit/fd98b3c033956f3a3b24ba50d7e9910faf770676))
* **delivery:** read retained native receipts by exact ID ([#897](https://github.com/intigraph/shantytown/issues/897)) ([d5c7470](https://github.com/intigraph/shantytown/commit/d5c7470a2a13c1501868449f247ca976538fdc32))
* **directives:** resolve trusted Camayoc declared directives ([#874](https://github.com/intigraph/shantytown/issues/874)) ([7bd6db8](https://github.com/intigraph/shantytown/commit/7bd6db868de7c054fccf46932926c6e2558dad43))
* **ephemeral:** admit a task job whose by_harness override selects no MCP servers ([#903](https://github.com/intigraph/shantytown/issues/903)) ([c493155](https://github.com/intigraph/shantytown/commit/c493155251c4376f346e7ed976a529b5fb784809))
* **ephemeral:** archive sessions and reap ended Codex homes ([#892](https://github.com/intigraph/shantytown/issues/892)) ([b167bd1](https://github.com/intigraph/shantytown/commit/b167bd198c0268270aa46addc630d4c96c287a03))
* **ephemeral:** declare the task before job work tools ([#882](https://github.com/intigraph/shantytown/issues/882)) ([33e35aa](https://github.com/intigraph/shantytown/commit/33e35aa2c8968f73a9f018295ca797cb03639f44))
* **ephemeral:** job-local runtime, ansible and uv dirs; name st's interpreter for validation ([#884](https://github.com/intigraph/shantytown/issues/884)) ([a2e1e76](https://github.com/intigraph/shantytown/commit/a2e1e76ad4292de78c75edfff3616f5dfb82073c))
* **ephemeral:** publish a task repair from any local branch except main ([#885](https://github.com/intigraph/shantytown/issues/885)) ([a0e2ba6](https://github.com/intigraph/shantytown/commit/a0e2ba6a709c10b4995dd638dc74c74e4e2eca2d))
* **ephemeral:** queue attended approvals and track existing directives ([#862](https://github.com/intigraph/shantytown/issues/862)) ([41f09a4](https://github.com/intigraph/shantytown/commit/41f09a42972705168a93e42844391c715471041d))
* **ephemeral:** record guarded merge gate decisions ([b167bd1](https://github.com/intigraph/shantytown/commit/b167bd198c0268270aa46addc630d4c96c287a03))
* **ephemeral:** record guarded merge gate decisions ([2efb304](https://github.com/intigraph/shantytown/commit/2efb304dfff5a98f94c49cdc1a1c818bc3a31ed8))
* **ephemeral:** retain bounded native exit diagnostics ([#871](https://github.com/intigraph/shantytown/issues/871)) ([684137e](https://github.com/intigraph/shantytown/commit/684137e03926eb5b6a74eefade20908cdf36077a))
* **ephemeral:** retry an unobserved Codex job start once when provably undelivered ([#886](https://github.com/intigraph/shantytown/issues/886)) ([96285ee](https://github.com/intigraph/shantytown/commit/96285eed624e8bc581bf850cb7014a8e54321e86))
* **events:** admit bounded external thread drafting actions ([#901](https://github.com/intigraph/shantytown/issues/901)) ([858f9af](https://github.com/intigraph/shantytown/commit/858f9afbf631426ae9b847db3c0d99f3a053edfa))
* **haul:** respect external blocker gates for active work ([#893](https://github.com/intigraph/shantytown/issues/893)) ([7478795](https://github.com/intigraph/shantytown/commit/74787950df815405bd98278ca8e16632696f451a))
* **jobs:** validate committed source without projected kit ([#864](https://github.com/intigraph/shantytown/issues/864)) ([926163e](https://github.com/intigraph/shantytown/commit/926163e3f81a2b56205c04f101278f1cc2942176))
* **plate:** revert directive rank tie-break that raised Quipu seeds timeouts ([#877](https://github.com/intigraph/shantytown/issues/877)) ([8b37d24](https://github.com/intigraph/shantytown/commit/8b37d24869ebd6c4bc8b442e898453177b5920ca))
* **publication:** allow repairs from pinned PR branches ([#866](https://github.com/intigraph/shantytown/issues/866)) ([b65fe33](https://github.com/intigraph/shantytown/commit/b65fe33d1ccef0fe7acfd7ad0885ede8510a9117))
* **retention:** admit bounded Codex SDK arg0 links ([#896](https://github.com/intigraph/shantytown/issues/896)) ([80e95c1](https://github.com/intigraph/shantytown/commit/80e95c170a7088eb32e1ce267aaf8d49eb43394c))
* **retention:** classify protected user managers exactly ([#900](https://github.com/intigraph/shantytown/issues/900)) ([baad109](https://github.com/intigraph/shantytown/commit/baad10994865388315ec923b4a555bec1d675049))
* **retention:** classify the protected user manager exactly ([baad109](https://github.com/intigraph/shantytown/commit/baad10994865388315ec923b4a555bec1d675049))
* **stats:** report bounded audit window coverage ([#867](https://github.com/intigraph/shantytown/issues/867)) ([2bafeb1](https://github.com/intigraph/shantytown/commit/2bafeb15172f6c07b6dc85293e417b79402dc5ac))
* **tend:** recover refused cycles and retry idle crew wakes ([#879](https://github.com/intigraph/shantytown/issues/879)) ([e4ba61f](https://github.com/intigraph/shantytown/commit/e4ba61f66ab6dae0691233fdfc280f0ff4724609))
* **verdict:** reconcile operator-pinned signer registrations ([#865](https://github.com/intigraph/shantytown/issues/865)) ([a765a6d](https://github.com/intigraph/shantytown/commit/a765a6d5ccc9d3bf1b5375aacd5e10b4485bc52a))

## [0.23.0](https://github.com/intigraph/shantytown/compare/v0.22.0...v0.23.0) (2026-11-29)


### Features

* **anchor:** show orphan operator directives to the administrator ([#732](https://github.com/intigraph/shantytown/issues/732)) ([ca25758](https://github.com/intigraph/shantytown/commit/ca2575837253d918994d36a00ec56477a0367558))
* **cost:** measured plan-share USD per item from account-window readings ([#742](https://github.com/intigraph/shantytown/issues/742)) ([eaa2940](https://github.com/intigraph/shantytown/commit/eaa29404f303c722f09103f31fea4ca50832a73d))
* **cost:** measured plan-share USD per item from account-window readings (aegis-59jx) ([eaa2940](https://github.com/intigraph/shantytown/commit/eaa29404f303c722f09103f31fea4ca50832a73d))
* **directive:** st captures operator messages verbatim into Quipu ([#764](https://github.com/intigraph/shantytown/issues/764)) ([75606cb](https://github.com/intigraph/shantytown/commit/75606cb1b8b7a8a47aa1a3ee7eefd7b1277ea2e4))
* **ephemeral:** [ephemeral.model_by_harness] pins a job's model per harness (aegis-j550) ([f0ab7e7](https://github.com/intigraph/shantytown/commit/f0ab7e7d54a9343622984c2e852d2c11d63d1b84))
* **ephemeral:** enforce job tool profiles on agy ([#793](https://github.com/intigraph/shantytown/issues/793)) ([0e25d2f](https://github.com/intigraph/shantytown/commit/0e25d2f5761f9b215cc20077d95e10d40a82229d))
* **ephemeral:** enforce job tool profiles on opencode ([#797](https://github.com/intigraph/shantytown/issues/797)) ([b07c80c](https://github.com/intigraph/shantytown/commit/b07c80c3b241ad1c140616b04ff03b62536d181b))
* **ephemeral:** every job is one Shuttle run behind a signer interface ([#758](https://github.com/intigraph/shantytown/issues/758)) ([b9123e8](https://github.com/intigraph/shantytown/commit/b9123e840f5ee39aa8a29b0a82faa26b96c49b1d))
* **ephemeral:** govern disk space — spawns queue below a free-space floor ([#761](https://github.com/intigraph/shantytown/issues/761)) ([d57a7d6](https://github.com/intigraph/shantytown/commit/d57a7d66d9015e8f7eb364a399136b872eae309b))
* **ephemeral:** pool management, per-job concurrency and queue TTL ([#749](https://github.com/intigraph/shantytown/issues/749)) ([49485c3](https://github.com/intigraph/shantytown/commit/49485c3957aad87996b9d254a691a36ed51d066a))
* **ephemeral:** queue over-cap spawns as tickets, drain on job end ([#737](https://github.com/intigraph/shantytown/issues/737)) ([f1916d6](https://github.com/intigraph/shantytown/commit/f1916d649337d68c174d75e2937a837be1bef9bc))
* **ephemeral:** queue over-cap spawns as tickets, drain on job end (aegis-cui) ([f1916d6](https://github.com/intigraph/shantytown/commit/f1916d649337d68c174d75e2937a837be1bef9bc))
* **ephemeral:** route queued tickets by harness cap and track share ([#739](https://github.com/intigraph/shantytown/issues/739)) ([352d7a5](https://github.com/intigraph/shantytown/commit/352d7a5e87c445b269fac48a3e6e47a1b3ca73e9))
* **incident-executor:** signed verdict creates one fix seed bound to the frozen launch input ([#816](https://github.com/intigraph/shantytown/issues/816)) ([fa37660](https://github.com/intigraph/shantytown/commit/fa376609ad9bc4724b7d03fae819cb7cf54b0094))
* **incident-executor:** signed verdict creates one fix seed bound to the frozen launch input (aegis-za4f.6.2) ([fa37660](https://github.com/intigraph/shantytown/commit/fa376609ad9bc4724b7d03fae819cb7cf54b0094))
* **incident:** bind review handoffs to task PR heads ([#856](https://github.com/intigraph/shantytown/issues/856)) ([360a06d](https://github.com/intigraph/shantytown/commit/360a06d8a63f88d2083b710ba8dfb8943397894b))
* **jobs:** refuse cron/interval job files; st work jobs new declares a job in Quipu (review fixes) ([#780](https://github.com/intigraph/shantytown/issues/780)) ([6c1c6d8](https://github.com/intigraph/shantytown/commit/6c1c6d858ff0b1da82bee3296adaff806c4922dd))
* **metrics:** fall back to finite command tasks when absent ([8dad658](https://github.com/intigraph/shantytown/commit/8dad658ee6755cd96ce3cbfabfe6375fd8ed734f))
* **metrics:** use finite command task fallback when absent ([#840](https://github.com/intigraph/shantytown/issues/840)) ([8dad658](https://github.com/intigraph/shantytown/commit/8dad658ee6755cd96ce3cbfabfe6375fd8ed734f))
* **quiet_time:** per-detector hold effect; media holds heavy builds only ([#800](https://github.com/intigraph/shantytown/issues/800)) ([4885fbc](https://github.com/intigraph/shantytown/commit/4885fbcebe5579bb4d4002fbae78211e92e92956))
* **quipu:** send X-Quipu-Priority: background from status-bar and poll reads ([#805](https://github.com/intigraph/shantytown/issues/805)) ([fb864e5](https://github.com/intigraph/shantytown/commit/fb864e560828c4bdf4f8011f12e4ac1250a91e3f))
* **refill:** consume the stored seeds_work_rank_v2 order in-lane ([#741](https://github.com/intigraph/shantytown/issues/741)) ([ebb8891](https://github.com/intigraph/shantytown/commit/ebb889137094436dc5cc1a5e192eaf4871bd6948))
* **refill:** consume the stored seeds_work_rank_v2 order in-lane (aegis-nwh) ([ebb8891](https://github.com/intigraph/shantytown/commit/ebb889137094436dc5cc1a5e192eaf4871bd6948))
* **settings:** re-emit drifted role settings and cycle stale live agents at idle ([#818](https://github.com/intigraph/shantytown/issues/818)) ([e2616af](https://github.com/intigraph/shantytown/commit/e2616af5daf393dd57c432f7c7200028129e0496))
* **spawn:** --drain-events recruits jobs from chaski pr-lifecycle events ([#776](https://github.com/intigraph/shantytown/issues/776)) ([cd27b9b](https://github.com/intigraph/shantytown/commit/cd27b9b9dd7ad487d85cbae70ba07e2f20478d51))
* **tend:** name held ready work at the stop, and raise a stalled lead holding it ([#798](https://github.com/intigraph/shantytown/issues/798)) ([f2471d3](https://github.com/intigraph/shantytown/commit/f2471d3d7d162391e8293965d738d09b2219b9d9))
* **tend:** notify the administrator on every new seed, batched, with likely duplicates ([#760](https://github.com/intigraph/shantytown/issues/760)) ([df94e25](https://github.com/intigraph/shantytown/commit/df94e258212253fcf6f69d76b0d27640177e4b47))


### Bug Fixes

* **anchor:** report unavailable plates as UNKNOWN ([#843](https://github.com/intigraph/shantytown/issues/843)) ([2e62653](https://github.com/intigraph/shantytown/commit/2e62653fe5149b57ff6a2017c4feb7bab9aab301))
* **auto-merge:** reserve generated releases for the publication lane ([#859](https://github.com/intigraph/shantytown/issues/859)) ([9ed494b](https://github.com/intigraph/shantytown/commit/9ed494baa368aeb71d2ee5fa7b5c5e546763cbd0))
* **codex-jobs:** ssh push works inside the job sandbox; watch a taken body before UNVERIFIED ([#825](https://github.com/intigraph/shantytown/issues/825)) ([c13466c](https://github.com/intigraph/shantytown/commit/c13466c015063cc9fc2e3b65935f93af18512d20))
* **codex-jobs:** ssh push works inside the job sandbox; watch a taken body before UNVERIFIED (aegis-cxy) ([c13466c](https://github.com/intigraph/shantytown/commit/c13466c015063cc9fc2e3b65935f93af18512d20))
* **codex:** capture launch phases and gate one Enter-only recovery ([#845](https://github.com/intigraph/shantytown/issues/845)) ([3da2f53](https://github.com/intigraph/shantytown/commit/3da2f5304ba2045c93b897b6fc8a97dd7b78d4f4))
* **codex:** wait out startup queues and accept bound native delivery proof ([#832](https://github.com/intigraph/shantytown/issues/832)) ([e5c1c96](https://github.com/intigraph/shantytown/commit/e5c1c96a1f62f7d15875d5c950a37090038f8139))
* declare typed and ROOT context read routes ([#833](https://github.com/intigraph/shantytown/issues/833)) ([95e39a1](https://github.com/intigraph/shantytown/commit/95e39a17882b419653582c2ba1535bb77638f19c))
* **defer:** use native Seeds dependency edges for bead gates ([#839](https://github.com/intigraph/shantytown/issues/839)) ([7eb4878](https://github.com/intigraph/shantytown/commit/7eb4878b103ff963d1f16935362b4ec81b5af3c7))
* **dispatch:** name the observed native state when a receipt cannot be retired ([#779](https://github.com/intigraph/shantytown/issues/779)) ([41cf822](https://github.com/intigraph/shantytown/commit/41cf822ab5443ace12a1ec7987a12b7293d200a1))
* **dispatch:** refuse st go to a holder before minting a receipt ([#740](https://github.com/intigraph/shantytown/issues/740)) ([0acdabd](https://github.com/intigraph/shantytown/commit/0acdabd0038bcfa6b8b4f81f963b84d432b2450a))
* **display:** publish one scoped crew observation from tend ([6942376](https://github.com/intigraph/shantytown/commit/69423765517c888c434311c1364c9074e58aa081))
* **display:** share a bounded tend roster observation with status bars ([#853](https://github.com/intigraph/shantytown/issues/853)) ([6942376](https://github.com/intigraph/shantytown/commit/69423765517c888c434311c1364c9074e58aa081))
* **drain-events:** cap PR review rounds at 3; one fix job per item+PR ([#792](https://github.com/intigraph/shantytown/issues/792)) ([cf8c5d0](https://github.com/intigraph/shantytown/commit/cf8c5d0316a22e5009414021ff43672b54902739))
* **drain-events:** cap PR review rounds at 3; one fix job per item+PR (aegis-za4f.21) ([cf8c5d0](https://github.com/intigraph/shantytown/commit/cf8c5d0316a22e5009414021ff43672b54902739))
* **ephemeral queue:** one bad ticket never ends a drain; recover dead claims once, refuse bad --checkout, cancel tickets (aegis-za4f.16) ([2f1730e](https://github.com/intigraph/shantytown/commit/2f1730e600ed998cc28e97ed388a662b68d58079))
* **ephemeral:** a failed MCP preparation no longer crashes a launch; reap a stalled LAUNCHING job ([2ca0ba1](https://github.com/intigraph/shantytown/commit/2ca0ba1f0da2cc00d73d348f3e142f79c66cb78d))
* **ephemeral:** a paste token the composer's row wrap split is one token, not foreign text ([#774](https://github.com/intigraph/shantytown/issues/774)) ([047a2e1](https://github.com/intigraph/shantytown/commit/047a2e181287101e26eba1576feda3d50016e268))
* **ephemeral:** admit a --checkout whose GitHub remote uses the repo's pre-move slug ([#748](https://github.com/intigraph/shantytown/issues/748)) ([43d8dcb](https://github.com/intigraph/shantytown/commit/43d8dcb0071392ac3d554e3ba1df445d5c28d2e1))
* **ephemeral:** admit a --checkout whose GitHub remote uses the repo's pre-move slug (aegis-za4f.16.1) ([43d8dcb](https://github.com/intigraph/shantytown/commit/43d8dcb0071392ac3d554e3ba1df445d5c28d2e1))
* **ephemeral:** admit st's own agy kit files at the folder-trust guard by digest ([#808](https://github.com/intigraph/shantytown/issues/808)) ([bc51e49](https://github.com/intigraph/shantytown/commit/bc51e49b8fc4a7949b663e12f635a2643c1277b7))
* **ephemeral:** admit verified version-only release bot authors ([#851](https://github.com/intigraph/shantytown/issues/851)) ([ba1b67b](https://github.com/intigraph/shantytown/commit/ba1b67b48eed63bfcc2c71b818b9ba3e7eebcee4))
* **ephemeral:** bind a no-MCP default profile for opencode task jobs ([#860](https://github.com/intigraph/shantytown/issues/860)) ([a927107](https://github.com/intigraph/shantytown/commit/a9271079ecaa0c3f9c5e1e2a9a0b9ba11e05e97c))
* **ephemeral:** clear gitignored cargo target/ from worktrees kept for their work ([#765](https://github.com/intigraph/shantytown/issues/765)) ([aaf0480](https://github.com/intigraph/shantytown/commit/aaf0480beeea869e2e0ab77e2e22d4879cb1c3fd))
* **ephemeral:** clear gitignored cargo target/ from worktrees kept for their work (aegis-cdp) ([aaf0480](https://github.com/intigraph/shantytown/commit/aaf0480beeea869e2e0ab77e2e22d4879cb1c3fd))
* **ephemeral:** deliver a job's result to its spawner, with a live wake ([#799](https://github.com/intigraph/shantytown/issues/799)) ([011f79b](https://github.com/intigraph/shantytown/commit/011f79bc5136f8d157a78c96147d5fc162074b25))
* **ephemeral:** emit the job harness role settings when none exist ([#788](https://github.com/intigraph/shantytown/issues/788)) ([8f22753](https://github.com/intigraph/shantytown/commit/8f227534d03df2ffe56a460759a7854a2d43742b))
* **ephemeral:** emit the job harness's role settings when none exist (aegis-j550) ([8f22753](https://github.com/intigraph/shantytown/commit/8f227534d03df2ffe56a460759a7854a2d43742b))
* **ephemeral:** failed MCP preparation no longer crashes a launch; reap stalled LAUNCHING jobs ([#753](https://github.com/intigraph/shantytown/issues/753)) ([2ca0ba1](https://github.com/intigraph/shantytown/commit/2ca0ba1f0da2cc00d73d348f3e142f79c66cb78d))
* **ephemeral:** job cards carry the configured model so jobs declare it ([#759](https://github.com/intigraph/shantytown/issues/759)) ([75ab11f](https://github.com/intigraph/shantytown/commit/75ab11f521e5854f564a42cee208e0217e95fda1))
* **ephemeral:** let a Codex task job read its own item without a prompt ([#738](https://github.com/intigraph/shantytown/issues/738)) ([81548af](https://github.com/intigraph/shantytown/commit/81548affd3ccd5306d377610e44944d6b70249c9))
* **ephemeral:** let a host declare scratch roots for Codex task jobs ([#854](https://github.com/intigraph/shantytown/issues/854)) ([ba239e8](https://github.com/intigraph/shantytown/commit/ba239e896c3bee2c4610d85b7283bc4003ebbb16))
* **ephemeral:** let a job launch in a repo that tracks its own .mcp.json ([#733](https://github.com/intigraph/shantytown/issues/733)) ([058c907](https://github.com/intigraph/shantytown/commit/058c907ed370aad10e7e2ba029a59294883c66b3))
* **ephemeral:** merge_gate judges the latest run per check, not superseded ones ([#783](https://github.com/intigraph/shantytown/issues/783)) ([daa0fe2](https://github.com/intigraph/shantytown/commit/daa0fe24230d2e114e23da978d1c8119b8e07a94))
* **ephemeral:** merge_gate judges the latest run per check, not superseded ones (aegis-es9d) ([daa0fe2](https://github.com/intigraph/shantytown/commit/daa0fe24230d2e114e23da978d1c8119b8e07a94))
* **ephemeral:** one bad ticket never ends a drain; recover dead claims, refuse bad --checkout, cancel tickets ([#746](https://github.com/intigraph/shantytown/issues/746)) ([2f1730e](https://github.com/intigraph/shantytown/commit/2f1730e600ed998cc28e97ed388a662b68d58079))
* **ephemeral:** publish item plates before job launch ([#848](https://github.com/intigraph/shantytown/issues/848)) ([01e2412](https://github.com/intigraph/shantytown/commit/01e2412d3fdc8c9d3d4c8462be58b12f86793d02))
* **ephemeral:** publish tested task repairs to the actual PR head ([#844](https://github.com/intigraph/shantytown/issues/844)) ([99af355](https://github.com/intigraph/shantytown/commit/99af355c6cc88e507f27a0820df1fa254fecc62f))
* **ephemeral:** read the merge gate's review policy from Quipu, failing closed ([#754](https://github.com/intigraph/shantytown/issues/754)) ([90764cd](https://github.com/intigraph/shantytown/commit/90764cd32cb846d252e76005b52ece7c9b354309))
* **ephemeral:** recognise opencode's composer when delivering a job ([#835](https://github.com/intigraph/shantytown/issues/835)) ([6a4506b](https://github.com/intigraph/shantytown/commit/6a4506b6c3031e113ccb76cc26f5de3a6d328ab6))
* **ephemeral:** refuse review/merge jobs at spawn when --repo is not on GitHub ([#736](https://github.com/intigraph/shantytown/issues/736)) ([a64732e](https://github.com/intigraph/shantytown/commit/a64732e7a5d19eea80072db35910f73b3ac3bda9))
* **ephemeral:** refuse review/merge jobs at spawn when --repo is not on GitHub (aegis-maw) ([a64732e](https://github.com/intigraph/shantytown/commit/a64732e7a5d19eea80072db35910f73b3ac3bda9))
* **ephemeral:** retire ended jobs' tool-profile settings, not only the per-agent file ([#824](https://github.com/intigraph/shantytown/issues/824)) ([6e6f6e2](https://github.com/intigraph/shantytown/commit/6e6f6e2845e0c2e5029db8cfe3834956244cf86e))
* **ephemeral:** slim task prompt for opencode local-model jobs ([#847](https://github.com/intigraph/shantytown/issues/847)) ([9bd8634](https://github.com/intigraph/shantytown/commit/9bd86340ca938c466b86d7b06b66d1fa1b4197f3))
* **ephemeral:** take the opencode job kit from the job's workspace ([#802](https://github.com/intigraph/shantytown/issues/802)) ([1946505](https://github.com/intigraph/shantytown/commit/1946505b33bb1ec5962ef21a2fb1d7946cd64823))
* **ephemeral:** tell task jobs to push and open the PR by hand when st repo pr fails ([#743](https://github.com/intigraph/shantytown/issues/743)) ([cb0c83b](https://github.com/intigraph/shantytown/commit/cb0c83b62d7195c3429e1c5db4918273dc1cd458))
* **ephemeral:** trust a job worktree whose instruction files provisioning created ([#735](https://github.com/intigraph/shantytown/issues/735)) ([1f6cf6a](https://github.com/intigraph/shantytown/commit/1f6cf6a7ed0ce3ca0012c18eeeab397eba730f48))
* **ephemeral:** trust a job worktree whose instruction files provisioning created (aegis-47ca) ([1f6cf6a](https://github.com/intigraph/shantytown/commit/1f6cf6a7ed0ce3ca0012c18eeeab397eba730f48))
* **ephemeral:** trust a job's .mcp.json only by the bytes provisioning wrote ([#750](https://github.com/intigraph/shantytown/issues/750)) ([11a278c](https://github.com/intigraph/shantytown/commit/11a278c1c928b761dfe1bd6a709d1d872e8f9dbe))
* **ephemeral:** verify reported verdicts through merge reader ([#842](https://github.com/intigraph/shantytown/issues/842)) ([b38eea2](https://github.com/intigraph/shantytown/commit/b38eea224cd1e0856ae5a6e14d628c0cab1d4ead))
* **ephemeral:** wait for a composer that is still filling with the job ([#836](https://github.com/intigraph/shantytown/issues/836)) ([22d483b](https://github.com/intigraph/shantytown/commit/22d483b971e07e7fe041a4b95d02c62d7024358c))
* **gate_verdict:** read gates typed with the published w3id GateApproval ([#794](https://github.com/intigraph/shantytown/issues/794)) ([33ddb9c](https://github.com/intigraph/shantytown/commit/33ddb9cc40b2b0a864e5c33ca977e979169bdd71))
* **gate_verdict:** read gates typed with the published w3id GateApproval (aegis-m5s.3) ([33ddb9c](https://github.com/intigraph/shantytown/commit/33ddb9cc40b2b0a864e5c33ca977e979169bdd71))
* **gate-verdict:** wait 60 s for /verdict/verify; a timeout is still no approval ([#817](https://github.com/intigraph/shantytown/issues/817)) ([095b9f6](https://github.com/intigraph/shantytown/commit/095b9f6165837ab32a05da2fd8e699efb79442e9))
* **gate-verdict:** wait 60 s for /verdict/verify; a timeout is still no approval (aegis-n0wc R1) ([095b9f6](https://github.com/intigraph/shantytown/commit/095b9f6165837ab32a05da2fd8e699efb79442e9))
* **hooks:** name the evidence command's reason when it fails ([#812](https://github.com/intigraph/shantytown/issues/812)) ([25969b5](https://github.com/intigraph/shantytown/commit/25969b5b5963c21e60bfd37d882c16c711282c17))
* **hooks:** name the evidence command's reason when it fails (aegis-9uq.1) ([25969b5](https://github.com/intigraph/shantytown/commit/25969b5b5963c21e60bfd37d882c16c711282c17))
* **hooks:** report a harness unused on the host as not-in-use ([#810](https://github.com/intigraph/shantytown/issues/810)) ([6b0015a](https://github.com/intigraph/shantytown/commit/6b0015aad9a17f36da36ac0f50f3dc93b1683728))
* **inbox:** a job or crew process can never sign as the operator ([#775](https://github.com/intigraph/shantytown/issues/775)) ([59ec6b8](https://github.com/intigraph/shantytown/commit/59ec6b88bb0e00c63cb3d0b454e991d3eceea707))
* **inbox:** scope stopped-owner evidence to the recipient host ([#834](https://github.com/intigraph/shantytown/issues/834)) ([4488cd4](https://github.com/intigraph/shantytown/commit/4488cd46777a6a609db86338b2e1afd90f1d7dca))
* **incident-consumer:** record too-deep events, document the post-link fsync fault (supersedes [#806](https://github.com/intigraph/shantytown/issues/806)) ([#807](https://github.com/intigraph/shantytown/issues/807)) ([0dcda37](https://github.com/intigraph/shantytown/commit/0dcda378028281df974664da651e038d36f163f1))
* **jobs:** preserve bounded HTTP error diagnostics ([#852](https://github.com/intigraph/shantytown/issues/852)) ([0e20a6e](https://github.com/intigraph/shantytown/commit/0e20a6e72bbaf85a646675c34b962acbf9ad3bf5))
* **jobs:** Turtle-escape job literals; docs move routines to `st work jobs new` ([#789](https://github.com/intigraph/shantytown/issues/789)) ([252f98f](https://github.com/intigraph/shantytown/commit/252f98f8123287d875154a9412b18a900d7c0c2d))
* **launch:** give opencode a measured startup allowance before "never observed live" ([#826](https://github.com/intigraph/shantytown/issues/826)) ([9fa4969](https://github.com/intigraph/shantytown/commit/9fa4969098090cd9b3d059b99ae723dcc825dd48))
* **launch:** give opencode a measured startup allowance before "never observed live" (aegis-j550) ([9fa4969](https://github.com/intigraph/shantytown/commit/9fa4969098090cd9b3d059b99ae723dcc825dd48))
* **merge-lane:** honest merge report, defer on a busy lane, one merge job per PR ([#813](https://github.com/intigraph/shantytown/issues/813)) ([ba71c55](https://github.com/intigraph/shantytown/commit/ba71c55d89bc0be8bca69099d7fa7d4c479d30ac))
* persist operator message shape and expose write refusals ([a6a3d77](https://github.com/intigraph/shantytown/commit/a6a3d775f8e0eefa7a1f99d6e5602140811f171f))
* persist the operator message shape and surface write refusals ([#855](https://github.com/intigraph/shantytown/issues/855)) ([a6a3d77](https://github.com/intigraph/shantytown/commit/a6a3d775f8e0eefa7a1f99d6e5602140811f171f))
* **pr-events:** cap failed launches at 3 and re-read the PR before spawning ([#815](https://github.com/intigraph/shantytown/issues/815)) ([44c11fc](https://github.com/intigraph/shantytown/commit/44c11fc348773b36b0072e897f7fcf12ae1f3c41))
* **pr-events:** cap failed launches at 3 and re-read the PR before spawning (aegis-qi22) ([44c11fc](https://github.com/intigraph/shantytown/commit/44c11fc348773b36b0072e897f7fcf12ae1f3c41))
* **pr-events:** persist capped escalation before settlement ([#830](https://github.com/intigraph/shantytown/issues/830)) ([5c313a8](https://github.com/intigraph/shantytown/commit/5c313a8e0da73050a5c174fc64d5d2b90ae849ea))
* **pr-events:** preserve capped escalation retries on current main ([5c313a8](https://github.com/intigraph/shantytown/commit/5c313a8e0da73050a5c174fc64d5d2b90ae849ea))
* **provision:** verify a profiled opencode job against its kit, not the shared role file ([#819](https://github.com/intigraph/shantytown/issues/819)) ([59dd157](https://github.com/intigraph/shantytown/commit/59dd157724cb795ac237f23967080eba4298ea85))
* **provision:** verify a profiled opencode job against its kit, not the shared role file (aegis-j550) ([59dd157](https://github.com/intigraph/shantytown/commit/59dd157724cb795ac237f23967080eba4298ea85))
* **prs:** enable auto-merge as soon as review passes ([#857](https://github.com/intigraph/shantytown/issues/857)) ([bcb3c0c](https://github.com/intigraph/shantytown/commit/bcb3c0c51b39200255c5902a7a4a42e8528a4950))
* **quiet-time:** distinguish disabled probes from failed observations ([#849](https://github.com/intigraph/shantytown/issues/849)) ([ceefd1c](https://github.com/intigraph/shantytown/commit/ceefd1c089eefdc339adcf33f297fff913a0c133))
* **reads:** declare typed and ROOT context routes before dispatch ([95e39a1](https://github.com/intigraph/shantytown/commit/95e39a17882b419653582c2ba1535bb77638f19c))
* **repo pr:** name the failing gh call, read back a lost create, admit st's kit, push before BLOCKED ([#744](https://github.com/intigraph/shantytown/issues/744)) ([fc1504d](https://github.com/intigraph/shantytown/commit/fc1504df508c04c937f3009c9e35ef32ed513c32))
* **repo pr:** name the preflight refusal's category ([#822](https://github.com/intigraph/shantytown/issues/822)) ([34aaee2](https://github.com/intigraph/shantytown/commit/34aaee22d26f9e427ddc4da2137cfaa7beac2938))
* **roles:** refuse the administrator as a lead's report ([#777](https://github.com/intigraph/shantytown/issues/777)) ([75f03f9](https://github.com/intigraph/shantytown/commit/75f03f922644eeb4761ace4f1d3facf186350912))
* **seeds:** board reads fall back from a refused push read ([#803](https://github.com/intigraph/shantytown/issues/803)) ([f83c355](https://github.com/intigraph/shantytown/commit/f83c3555b42380363e12b94a7a70ca08af80ae3c))
* **share:** surface the failing tool's stderr when a publish command fails ([#751](https://github.com/intigraph/shantytown/issues/751)) ([d4cb4a3](https://github.com/intigraph/shantytown/commit/d4cb4a305ef56203a0c789bdb9a4ac571daf952e))
* **spawn:** a refused launch records why, so the ledger can name the cause ([#773](https://github.com/intigraph/shantytown/issues/773)) ([808b561](https://github.com/intigraph/shantytown/commit/808b5614ee2c48ea4216d930e7cfb363971d89f4))
* **spawn:** record why a job was not delivered instead of the generic reason ([#747](https://github.com/intigraph/shantytown/issues/747)) ([3c4e416](https://github.com/intigraph/shantytown/commit/3c4e416d53c4fd52d5df7f52f5f6e784aa15f9e8))
* **spawn:** record why a job was not delivered, not "job prompt not delivered to the pane" ([3c4e416](https://github.com/intigraph/shantytown/commit/3c4e416d53c4fd52d5df7f52f5f6e784aa15f9e8))
* **spawn:** refuse a task job on an item that already has a live or queued one ([#782](https://github.com/intigraph/shantytown/issues/782)) ([504701e](https://github.com/intigraph/shantytown/commit/504701e02109490b6f7a9d00271de0496ef963df))
* **spawn:** refuse a task job with no --repo before anything is queued ([#745](https://github.com/intigraph/shantytown/issues/745)) ([9703d25](https://github.com/intigraph/shantytown/commit/9703d25ce12c22d0f9e92a466deca8aec1e070b2))
* **stop-failure:** route API-error stops to the card's lead, not the administrator ([#762](https://github.com/intigraph/shantytown/issues/762)) ([a4488ad](https://github.com/intigraph/shantytown/commit/a4488ad5a5e02ffa32e11697c1b0916d43e07157))
* **tend:** run owner census before best-effort rotation (aegis-9emo) ([1f9780f](https://github.com/intigraph/shantytown/commit/1f9780fa48d3ca6a61b121c44fafd67bed9fc6e8))
* **tend:** run the fleet-owner census before best-effort rotation ([#837](https://github.com/intigraph/shantytown/issues/837)) ([1f9780f](https://github.com/intigraph/shantytown/commit/1f9780fa48d3ca6a61b121c44fafd67bed9fc6e8))
* **tmux:** never let a send-keys literal end in ';' ([#814](https://github.com/intigraph/shantytown/issues/814)) ([cbd0fe0](https://github.com/intigraph/shantytown/commit/cbd0fe0ba7f16dfeb18b4560c03c211f56fda4f7))
* **work-item:** refuse to close an item whose deploy admission is still open ([#767](https://github.com/intigraph/shantytown/issues/767)) ([03619c4](https://github.com/intigraph/shantytown/commit/03619c4c1581af943f527015ce70af6ece75f384))
* **work-item:** refuse to close an item whose deploy admission is still open (aegis-1z0) ([03619c4](https://github.com/intigraph/shantytown/commit/03619c4c1581af943f527015ce70af6ece75f384))
* **work:** reject unblocks metadata on ordinary work items ([#838](https://github.com/intigraph/shantytown/issues/838)) ([8ac7dde](https://github.com/intigraph/shantytown/commit/8ac7ddee073829c8379e1587adee5ee80d5fe58e))


### Performance Improvements

* **cache:** coalesce projection watermark observations ([#846](https://github.com/intigraph/shantytown/issues/846)) ([592a8c9](https://github.com/intigraph/shantytown/commit/592a8c9e87360efcad0d337e4eb87a4d186fc5ab))


### Documentation

* bring the README and the book up to date with 0.22 ([#820](https://github.com/intigraph/shantytown/issues/820)) ([529ee35](https://github.com/intigraph/shantytown/commit/529ee35d6d656b434a1884b7a7e41dd9dc12ccbc))
* **message-graph:** Chaski owns the message lifecycle ([#769](https://github.com/intigraph/shantytown/issues/769)) ([35d2853](https://github.com/intigraph/shantytown/commit/35d285313a83316fcb43d29b87fe137349a2b685))


### Tests

* **ephemeral:** account for source transaction observations ([01e2412](https://github.com/intigraph/shantytown/commit/01e2412d3fdc8c9d3d4c8462be58b12f86793d02))
* **ephemeral:** prove [ephemeral.model_by_harness] beats [model.by_role] worker ([#763](https://github.com/intigraph/shantytown/issues/763)) ([f0ab7e7](https://github.com/intigraph/shantytown/commit/f0ab7e7d54a9343622984c2e852d2c11d63d1b84))

## [0.22.0](https://github.com/intigraph/shantytown/compare/v0.21.0...v0.22.0) (2026-11-25)


### Features

* **ephemeral:** let leads spawn, stop and retry ephemeral jobs ([#725](https://github.com/intigraph/shantytown/issues/725)) ([cc04840](https://github.com/intigraph/shantytown/commit/cc04840ba84e1892d636cb016caece6f60cb9bab))
* **recruiter:** compose verified-wake signed handoff ([#702](https://github.com/intigraph/shantytown/issues/702)) ([545e40f](https://github.com/intigraph/shantytown/commit/545e40f3b450b117fa3baa3c196a6c7b1e582631))


### Bug Fixes

* **ephemeral:** make attended Codex task jobs usable ([#726](https://github.com/intigraph/shantytown/issues/726)) ([34b80e1](https://github.com/intigraph/shantytown/commit/34b80e1efdd442d5c35e9b6935e502b409b8a514))
* **ephemeral:** record the forge's canonical repo for task jobs ([#731](https://github.com/intigraph/shantytown/issues/731)) ([a37e999](https://github.com/intigraph/shantytown/commit/a37e9997f2e69c3a27703968e6a7b571c5d1f725))
* **ephemeral:** record the forge's canonical repo for task jobs (aegis-za4f) ([a37e999](https://github.com/intigraph/shantytown/commit/a37e9997f2e69c3a27703968e6a7b571c5d1f725))
* **ephemeral:** sandbox profile for local Codex task jobs and their worktree gitdir ([#728](https://github.com/intigraph/shantytown/issues/728)) ([28f5fcf](https://github.com/intigraph/shantytown/commit/28f5fcf2bcef7924a5bc025946cdb5b9be7af7e2))
* prevent bound Codex jobs waiting on interactive approval ([#699](https://github.com/intigraph/shantytown/issues/699)) ([cfe8102](https://github.com/intigraph/shantytown/commit/cfe810202860a848622524a29ae58a5df6d1d31b))
* **tracker:** keep the real refusal when an update fails ([#729](https://github.com/intigraph/shantytown/issues/729)) ([5f85d7e](https://github.com/intigraph/shantytown/commit/5f85d7e78fe20287f1e94a0f79b9085cb2f166c1))
* **tracker:** keep the real refusal when an update fails (aegis-akze) ([5f85d7e](https://github.com/intigraph/shantytown/commit/5f85d7e78fe20287f1e94a0f79b9085cb2f166c1))


### Performance Improvements

* **cache:** preserve owner displays across message-window writes ([#723](https://github.com/intigraph/shantytown/issues/723)) ([5df529f](https://github.com/intigraph/shantytown/commit/5df529f94fd71ab52b75c390fd943a189f21cc4c))
* **seeds:** one candidate arm and one guard arm per graph for exact owners ([#727](https://github.com/intigraph/shantytown/issues/727)) ([b420198](https://github.com/intigraph/shantytown/commit/b4201983c92f613c47c71384bcf60423e54d479e))
* **seeds:** one candidate arm and one guard arm per graph for exact owners (aegis-ygz) ([b420198](https://github.com/intigraph/shantytown/commit/b4201983c92f613c47c71384bcf60423e54d479e))


### Tests

* make plain pytest find the tests package ([#730](https://github.com/intigraph/shantytown/issues/730)) ([f2fa4bf](https://github.com/intigraph/shantytown/commit/f2fa4bfb94a281f031a86beb93f260e5e21964ce))

## [0.21.0](https://github.com/intigraph/shantytown/compare/v0.20.0...v0.21.0) (2026-11-24)


### Features

* add offline watch template and evidence replay ([#698](https://github.com/intigraph/shantytown/issues/698)) ([d7a9bfb](https://github.com/intigraph/shantytown/commit/d7a9bfb89fbb84298701cce704ddb85c920963a3))
* add protected native review enqueue process adapter ([#708](https://github.com/intigraph/shantytown/issues/708)) ([d09cf1b](https://github.com/intigraph/shantytown/commit/d09cf1b97d2db88ca941d8bf8df343b30b6040a2))
* **backlog:** keep operations records off plates, rank, feed and counts ([#673](https://github.com/intigraph/shantytown/issues/673)) ([4045027](https://github.com/intigraph/shantytown/commit/4045027aeb3cf8933704f57c4cc80af615612a9f))
* **ci:** check shared service admission on merge groups ([43129bd](https://github.com/intigraph/shantytown/commit/43129bd836ff9f305cd4fb1b1e27a1b7e35b17ee))
* **ci:** gate merge groups on current shared service admission ([#677](https://github.com/intigraph/shantytown/issues/677)) ([43129bd](https://github.com/intigraph/shantytown/commit/43129bd836ff9f305cd4fb1b1e27a1b7e35b17ee))
* **duties:** keep repair records out of backlog and close on verified recovery ([#687](https://github.com/intigraph/shantytown/issues/687)) ([5faafb5](https://github.com/intigraph/shantytown/commit/5faafb5ba1e5bd461ac7a5b6b74b89a1125ae868))
* forward explicit duplicate intake decisions to seeds ([2ea2799](https://github.com/intigraph/shantytown/commit/2ea2799f2816b9300c9cd122089cbfe62446c647))
* forward explicit duplicate intake decisions to Seeds ([#721](https://github.com/intigraph/shantytown/issues/721)) ([2ea2799](https://github.com/intigraph/shantytown/commit/2ea2799f2816b9300c9cd122089cbfe62446c647))
* hand verified review reports to an opt-in enqueue Action ([#705](https://github.com/intigraph/shantytown/issues/705)) ([f3e7f02](https://github.com/intigraph/shantytown/commit/f3e7f02015f5339bad8b8c87cbb38b8d9c8c372c))
* keep overseer Asks out of worker queues ([#697](https://github.com/intigraph/shantytown/issues/697)) ([1e31ea9](https://github.com/intigraph/shantytown/commit/1e31ea9cf5b33d47f3ff564142e145c637c2c6fe))
* persist approved review enqueue intents ([#667](https://github.com/intigraph/shantytown/issues/667)) ([b4d5a1f](https://github.com/intigraph/shantytown/commit/b4d5a1fa1438c98abf64a3166e5f8c6df0f9c0ba))
* prepare durable recruiter admission through controller CLI ([#666](https://github.com/intigraph/shantytown/issues/666)) ([f0250b2](https://github.com/intigraph/shantytown/commit/f0250b2e936ee51cf0f89c26ace4745fb49a619b))
* prepare native enqueue bindings from controller custody ([#709](https://github.com/intigraph/shantytown/issues/709)) ([ea932e1](https://github.com/intigraph/shantytown/commit/ea932e19d5b511aa06ad6f0fad051c20abd93f8b))
* prepare recruiter handoffs with protected durable nonce state ([#665](https://github.com/intigraph/shantytown/issues/665)) ([68961b7](https://github.com/intigraph/shantytown/commit/68961b71664e00c8c3626bc91b611a0841aa4b87))
* qualify signed recruiter requests in the existing controller ([#664](https://github.com/intigraph/shantytown/issues/664)) ([03b9eab](https://github.com/intigraph/shantytown/commit/03b9eabb367b8c795889e5325808c83ce28191d9))
* **recruiter:** accept one protected inherited controller connection ([#695](https://github.com/intigraph/shantytown/issues/695)) ([d609867](https://github.com/intigraph/shantytown/commit/d6098673c3035c83cf726127faf1220fead60a44))
* **recruiter:** bound signed controller channel exchanges ([#683](https://github.com/intigraph/shantytown/issues/683)) ([2cd8f48](https://github.com/intigraph/shantytown/commit/2cd8f483f415939aa54b0d2e94f547482edc3a83))
* **recruiter:** bridge signed controller requests through native spawn ([#688](https://github.com/intigraph/shantytown/issues/688)) ([c9c34c1](https://github.com/intigraph/shantytown/commit/c9c34c17792cffecff68312be9b3793ed693496f))
* **recruiter:** connect signed requests to controller launch ([#690](https://github.com/intigraph/shantytown/issues/690)) ([c7e6f15](https://github.com/intigraph/shantytown/commit/c7e6f15ad97781b77a5996f57a4469b4090e7c1b))
* **recruiter:** pin the controller endpoint before connecting ([#694](https://github.com/intigraph/shantytown/issues/694)) ([e7f9b54](https://github.com/intigraph/shantytown/commit/e7f9b54064d4abcc5eb51bdc00f853d0a7311ee5))
* **recruiter:** prepare signed frames through connected controller channels ([#684](https://github.com/intigraph/shantytown/issues/684)) ([1c28ddc](https://github.com/intigraph/shantytown/commit/1c28ddc7f37a8c18b11b5fd54e09ae470a3365ac))
* **recruiter:** qualify scoped exact-head reviews with live handoff gated ([#662](https://github.com/intigraph/shantytown/issues/662)) ([ac947ac](https://github.com/intigraph/shantytown/commit/ac947ac9febea9e43e6f5e6d8fa488c1fc101414))
* separate attended review enqueue custody and native admission ([#718](https://github.com/intigraph/shantytown/issues/718)) ([855a3f0](https://github.com/intigraph/shantytown/commit/855a3f00b5570603080c46641dbd64b8156af01d))
* **spawn:** bind job context and tool profiles ([#672](https://github.com/intigraph/shantytown/issues/672)) ([fa01ffa](https://github.com/intigraph/shantytown/commit/fa01ffa14033f3d606eb0070d8435ce286f646c1))
* **spawn:** give attended Codex jobs their exact allowlist as exec-policy rules ([#659](https://github.com/intigraph/shantytown/issues/659)) ([f327e6b](https://github.com/intigraph/shantytown/commit/f327e6b0a5110663e10d926b61e11aed0db68dad))
* **spawn:** per-job verdicts, usage on the ledger and job-only read servers ([#679](https://github.com/intigraph/shantytown/issues/679)) ([5a12db8](https://github.com/intigraph/shantytown/commit/5a12db8efdd2223c24237786dd8f3c297c4d25fe))
* validate triage reports and plan shadow follow-up intents ([#678](https://github.com/intigraph/shantytown/issues/678)) ([2a3c559](https://github.com/intigraph/shantytown/commit/2a3c559c9e05a4a375b0da25bc377a8ca735c675))
* verify operator-pinned native code closure under source leases ([#710](https://github.com/intigraph/shantytown/issues/710)) ([c131c49](https://github.com/intigraph/shantytown/commit/c131c49f661e36008f5c48ad27f240e72fb914aa))
* **watch:** separate safety activation and improvement evidence ([#675](https://github.com/intigraph/shantytown/issues/675)) ([f5aae92](https://github.com/intigraph/shantytown/commit/f5aae92e8b0f7d202fd0d9343db5be942b76ee8e))


### Bug Fixes

* **cache:** coalesce simultaneous bounded-stale reads ([#704](https://github.com/intigraph/shantytown/issues/704)) ([b3d406b](https://github.com/intigraph/shantytown/commit/b3d406b8bf4aab8672aa9864a314e18ba676fa93))
* **codex:** retain persistent daemon pointer after native startup ([#713](https://github.com/intigraph/shantytown/issues/713)) ([05a0418](https://github.com/intigraph/shantytown/commit/05a0418784878af1a26d2cdb405a8ee1f970bfc1))
* **delivery:** defer busy Codex sends until idle custody recovery ([#712](https://github.com/intigraph/shantytown/issues/712)) ([bdb57a1](https://github.com/intigraph/shantytown/commit/bdb57a1ac896a1315845653977717ea5e93bc839))
* **delivery:** honor busy Codex queue footer ([#680](https://github.com/intigraph/shantytown/issues/680)) ([5299a43](https://github.com/intigraph/shantytown/commit/5299a43c35da69805f1f3f61ac0386c290175809))
* **delivery:** honor busy Codex queue footer (aegis-nlc0) ([5299a43](https://github.com/intigraph/shantytown/commit/5299a43c35da69805f1f3f61ac0386c290175809))
* **duties:** accept an operator-closed repair after a re-route ([#696](https://github.com/intigraph/shantytown/issues/696)) ([e0a982d](https://github.com/intigraph/shantytown/commit/e0a982d8fb74fafe870e2c6ad88c3b6d54b41188))
* enqueue attended review approvals through durable custody ([#717](https://github.com/intigraph/shantytown/issues/717)) ([5a597aa](https://github.com/intigraph/shantytown/commit/5a597aa3f5cabe60ad527eb3ecfd19b12a9de1cf))
* **ephemeral:** name the foreign composer row when job delivery refuses ([#692](https://github.com/intigraph/shantytown/issues/692)) ([ff7373f](https://github.com/intigraph/shantytown/commit/ff7373f0bde38d673df4c33bad2c89a02d7a75fe))
* **ephemeral:** retire completed job settings during teardown and reap ([#714](https://github.com/intigraph/shantytown/issues/714)) ([ee19568](https://github.com/intigraph/shantytown/commit/ee19568651d42b17302dab112fc0d5b2d99c81cf))
* **jobs:** accept the admitted job server on a refilter pass ([#682](https://github.com/intigraph/shantytown/issues/682)) ([6c115c7](https://github.com/intigraph/shantytown/commit/6c115c7fa034d46965201f98219ef7627e5cef4b))
* **jobs:** hide unselected skills the repository itself tracks ([#689](https://github.com/intigraph/shantytown/issues/689)) ([70f2650](https://github.com/intigraph/shantytown/commit/70f26502fefc24774f7e4abc88bb21536fe4357b))
* **jobs:** put attended Codex job rules in the job-owned CODEX_HOME ([#685](https://github.com/intigraph/shantytown/issues/685)) ([677f82b](https://github.com/intigraph/shantytown/commit/677f82bd18901908e90cf9ccac459ae179c5c225))
* **jobs:** trust guard admits the job's own bound job-only servers ([#686](https://github.com/intigraph/shantytown/issues/686)) ([b21002c](https://github.com/intigraph/shantytown/commit/b21002c81aec7a7a81a324d4abf863a000d1b19b))
* **launch:** answer Claude Code's unnumbered trust dialog, only for a clean job worktree ([#655](https://github.com/intigraph/shantytown/issues/655)) ([7d000f1](https://github.com/intigraph/shantytown/commit/7d000f115310678a76b34b9abbd1ccdae51ce0aa))
* refuse uncharged redirects in budgeted reads ([#711](https://github.com/intigraph/shantytown/issues/711)) ([4ac1763](https://github.com/intigraph/shantytown/commit/4ac176316eea10d55745d1f7c3f72a70e777acc6))
* retire legacy merge jobs when review enqueue is enabled ([#707](https://github.com/intigraph/shantytown/issues/707)) ([ba44bf4](https://github.com/intigraph/shantytown/commit/ba44bf4385bc01a82caf9b313c667e1bb1a2d453))
* **scrub:** retain persistent coverage during producer cleanup ([#715](https://github.com/intigraph/shantytown/issues/715)) ([a2f8106](https://github.com/intigraph/shantytown/commit/a2f81068dc3b52654e151de50887c6090f4f1f42))
* **seeds:** name the SDK's push-read refusal instead of discarding it ([#693](https://github.com/intigraph/shantytown/issues/693)) ([ce55a23](https://github.com/intigraph/shantytown/commit/ce55a233aae5ca729e2fc6863592db8faabca151))
* **spawn:** allow guarded reports from Codex task and triage jobs ([#674](https://github.com/intigraph/shantytown/issues/674)) ([6fc8c2f](https://github.com/intigraph/shantytown/commit/6fc8c2fff7581d87e1a7dda2e6d946b295693ac0))
* **spawn:** bind task trust to provisioned consent bytes ([#669](https://github.com/intigraph/shantytown/issues/669)) ([86006af](https://github.com/intigraph/shantytown/commit/86006af8a7f86356886e2d40ec3488a6d520adf6))
* **spawn:** carry the job's item in its prompt and name the commit-author command ([#660](https://github.com/intigraph/shantytown/issues/660)) ([a5194ae](https://github.com/intigraph/shantytown/commit/a5194aea29f5e417c8dbc810a1f0253b2484f920))
* **spawn:** judge each side of a mid-row paste token in the job composer ([#663](https://github.com/intigraph/shantytown/issues/663)) ([3ee9578](https://github.com/intigraph/shantytown/commit/3ee9578d84af338a2066d7a588809d58d5b212f5))
* **spawn:** keep a Claude job's allowlist after launch provisioning ([#661](https://github.com/intigraph/shantytown/issues/661)) ([0388328](https://github.com/intigraph/shantytown/commit/0388328ad03ca45524608ec3d384c55cc084271b))
* **spawn:** read a Codex job's typed prompt in an 80-column pane ([#658](https://github.com/intigraph/shantytown/issues/658)) ([9d560be](https://github.com/intigraph/shantytown/commit/9d560be4a5866de68ef74769a4b14a582c951c9b))
* **spawn:** report directly with a nonempty inline summary ([#681](https://github.com/intigraph/shantytown/issues/681)) ([3864527](https://github.com/intigraph/shantytown/commit/3864527a4b1fd893e9bd3d78af66d44b68bb940a))
* **spawn:** trust a codex job's workspace before launch ([#657](https://github.com/intigraph/shantytown/issues/657)) ([beb69ea](https://github.com/intigraph/shantytown/commit/beb69eaf29f973bf679948401cb33c94b361f135))
* **spawn:** trust a codex job's workspace before launch, untrust at teardown ([beb69ea](https://github.com/intigraph/shantytown/commit/beb69eaf29f973bf679948401cb33c94b361f135))
* **tmux:** wait for a busy Codex composer to paint the typed body ([#691](https://github.com/intigraph/shantytown/issues/691)) ([728e60d](https://github.com/intigraph/shantytown/commit/728e60d11a16aeffbf672b67279b35d3996d3900))
* wait for Codex startup anchor before ephemeral job delivery ([#703](https://github.com/intigraph/shantytown/issues/703)) ([934a90c](https://github.com/intigraph/shantytown/commit/934a90c4bf935c78e50984953fbf1c307b13b7a1))


### Performance Improvements

* coalesce display reads and add opt-in host admission budget ([#706](https://github.com/intigraph/shantytown/issues/706)) ([1425292](https://github.com/intigraph/shantytown/commit/14252924701f752e977f53c702c8062c17ca33e2))
* **inbox:** serve the status-bar count from a short per-agent cache ([#668](https://github.com/intigraph/shantytown/issues/668)) ([a21237a](https://github.com/intigraph/shantytown/commit/a21237abaf6dec1fdc986393ead7ea5247581675))
* **overdue:** back off the marker scan for unconfirmed reminders ([#670](https://github.com/intigraph/shantytown/issues/670)) ([46035d0](https://github.com/intigraph/shantytown/commit/46035d044a72ef4214bde9cc3755be6744a83663))
* **stop-policy:** let the administrator stop hook reuse reads for 300s ([#671](https://github.com/intigraph/shantytown/issues/671)) ([8e0bb81](https://github.com/intigraph/shantytown/commit/8e0bb812e600c8bf3b2e7673b44b6b9433e95138))


### Documentation

* describe review enqueue acceptance evidence ([#716](https://github.com/intigraph/shantytown/issues/716)) ([e6d1edc](https://github.com/intigraph/shantytown/commit/e6d1edc43f1da2686550f92ad94ebfdaaaaf4576))


### Tests

* **display:** classify exiting dead processes without false survivors ([#676](https://github.com/intigraph/shantytown/issues/676)) ([baf5a3a](https://github.com/intigraph/shantytown/commit/baf5a3a99d8327633c53811b28ae8771fb4abe5a))
* guard attended enqueue request identity before native calls ([#719](https://github.com/intigraph/shantytown/issues/719)) ([15d147f](https://github.com/intigraph/shantytown/commit/15d147fe5604ed45ea1c7d65f943c488e7f1d266))

## [0.20.0](https://github.com/intigraph/shantytown/compare/v0.19.0...v0.20.0) (2026-11-21)


### Features

* **ephemeral:** exact permission allowlist for attended review/merge jobs ([#644](https://github.com/intigraph/shantytown/issues/644)) ([326e825](https://github.com/intigraph/shantytown/commit/326e825251170ea89de5c3553bf54f22ffba3ae8))
* **inbox:** let sd expire window mail; delivery lookups keep expired mail ([#648](https://github.com/intigraph/shantytown/issues/648)) ([efa7c48](https://github.com/intigraph/shantytown/commit/efa7c488f1a32d5613d43ebeff06fd277fbe228c))
* **plate:** count admission outcomes durably (live, snapshot, unknown) ([#642](https://github.com/intigraph/shantytown/issues/642)) ([343074f](https://github.com/intigraph/shantytown/commit/343074fdf4af3016e4cc81fdc1716f0b572772ae))


### Bug Fixes

* **crew-display:** hold the display census 120s and name its producer ([#649](https://github.com/intigraph/shantytown/issues/649)) ([cda74b9](https://github.com/intigraph/shantytown/commit/cda74b9f15bdc455339cc87b42ed639f7ef9c0c6))
* **crew-display:** hold the display census 120s and name its producer (aegis-az3d) ([cda74b9](https://github.com/intigraph/shantytown/commit/cda74b9f15bdc455339cc87b42ed639f7ef9c0c6))
* **crew:** reuse a recent st crew --count answer for 5 minutes ([#651](https://github.com/intigraph/shantytown/issues/651)) ([fbffaaf](https://github.com/intigraph/shantytown/commit/fbffaafefd3111958d8b635d92591040faa8d162))
* **hold:** a bare `st fleet hold <name>` reads status; setting needs --set (aegis-e5r1) ([16b88a9](https://github.com/intigraph/shantytown/commit/16b88a92ba2d3ebfc3d4a74dbf3e0867f0cbc002))
* **hold:** a bare st fleet hold &lt;name&gt; reads status; setting needs --set ([#650](https://github.com/intigraph/shantytown/issues/650)) ([16b88a9](https://github.com/intigraph/shantytown/commit/16b88a92ba2d3ebfc3d4a74dbf3e0867f0cbc002))
* **query-identity:** label every st verb; keep the label in executor workers ([#646](https://github.com/intigraph/shantytown/issues/646)) ([a9c2eff](https://github.com/intigraph/shantytown/commit/a9c2eff224aa4ce7e773e75836ca6363a738258e))
* **query-identity:** label every st verb; keep the label in executor workers (aegis-z29i) ([a9c2eff](https://github.com/intigraph/shantytown/commit/a9c2eff224aa4ce7e773e75836ca6363a738258e))
* **query-identity:** name a session-less producer on every sd child ([#647](https://github.com/intigraph/shantytown/issues/647)) ([52f2af1](https://github.com/intigraph/shantytown/commit/52f2af1c7234c54190624b33d971080b9694a390))
* **query-identity:** name a session-less producer on every sd child (aegis-yc6f) ([52f2af1](https://github.com/intigraph/shantytown/commit/52f2af1c7234c54190624b33d971080b9694a390))
* **seeds:** stale_ok() reads skip the exact /watermark fence ([#652](https://github.com/intigraph/shantytown/issues/652)) ([c21c400](https://github.com/intigraph/shantytown/commit/c21c400ed07a44ba32864fd422805b234e6e8429))
* **seeds:** stale_ok() reads skip the exact /watermark fence (aegis-jve) ([c21c400](https://github.com/intigraph/shantytown/commit/c21c400ed07a44ba32864fd422805b234e6e8429))
* **work:** verify an st comment by one exact read, never the comment family ([#653](https://github.com/intigraph/shantytown/issues/653)) ([22908ee](https://github.com/intigraph/shantytown/commit/22908ee562d642a37dc1bac16f9418313eec62d1))


### Performance Improvements

* **seeds:** candidate-scan readiness shares one watermark ([#654](https://github.com/intigraph/shantytown/issues/654)) ([905ec30](https://github.com/intigraph/shantytown/commit/905ec3070d9ada10abb3c1bc28f3a1c0c105d95c))
* **seeds:** candidate-scan readiness shares one watermark (aegis-jve) ([905ec30](https://github.com/intigraph/shantytown/commit/905ec3070d9ada10abb3c1bc28f3a1c0c105d95c))

## [0.19.0](https://github.com/intigraph/shantytown/compare/v0.18.1...v0.19.0) (2026-11-19)


### Features

* **duties:** scope a duty to its own host ([#635](https://github.com/intigraph/shantytown/issues/635)) ([e1336d8](https://github.com/intigraph/shantytown/commit/e1336d896d6e14cf6731c5136554c800e46d8eee))
* **queue:** refuse out-of-order assignment, not only dispatch ([#638](https://github.com/intigraph/shantytown/issues/638)) ([a313c2c](https://github.com/intigraph/shantytown/commit/a313c2c0a4cc927399991ed331d390e327919732))
* **quipu:** background reads back off while quipu is busy; send X-Quipu-Priority ([#641](https://github.com/intigraph/shantytown/issues/641)) ([7b1f6b4](https://github.com/intigraph/shantytown/commit/7b1f6b4883129cbb2770a639c24d05fe02546ac4))


### Bug Fixes

* **jobs:** record a masked tail of a failed run in the job detail ([#639](https://github.com/intigraph/shantytown/issues/639)) ([9c0c5f9](https://github.com/intigraph/shantytown/commit/9c0c5f9dd9a8e5e1d6653b8ae5dc342cc2b777ff))
* **owned-work:** measure a stopped owner whose crew card is gone ([#634](https://github.com/intigraph/shantytown/issues/634)) ([be47a98](https://github.com/intigraph/shantytown/commit/be47a9814419db3cc3bda79440b8a870a3e53515))
* **plate:** count from a fresh snapshot when quipu is busy instead of refusing ([#640](https://github.com/intigraph/shantytown/issues/640)) ([954da42](https://github.com/intigraph/shantytown/commit/954da42fa844bc1d529e4f1df4e71e4b3669a508))


### Performance Improvements

* **inbox:** acknowledge named messages by exact receipt, not every window ([#637](https://github.com/intigraph/shantytown/issues/637)) ([55a8c50](https://github.com/intigraph/shantytown/commit/55a8c50cebab8c8765601c8a5a3b27e68a0b0de2))
* **seeds:** 60s bounded-staleness reads for stop hooks and inbox views ([#643](https://github.com/intigraph/shantytown/issues/643)) ([0d71eaa](https://github.com/intigraph/shantytown/commit/0d71eaa79da47639161871e0274e0d9536f55d23))

## [0.18.1](https://github.com/intigraph/shantytown/compare/v0.18.0...v0.18.1) (2026-11-18)


### Bug Fixes

* read published workflow, gate, job and dependency vocabulary ([#596](https://github.com/intigraph/shantytown/issues/596)) ([cdad860](https://github.com/intigraph/shantytown/commit/cdad860b3dc71d2674c870b9eb47e5089211e418))

## [0.18.0](https://github.com/intigraph/shantytown/compare/v0.17.0...v0.18.0) (2026-11-15)


### Features

* **queue:** add opt-in ranked intake and dispatch gates ([#630](https://github.com/intigraph/shantytown/issues/630)) ([c064b3f](https://github.com/intigraph/shantytown/commit/c064b3fbaf658c2c1444740caf6c7ccccdbfca2e))


### Continuous Integration

* report required checks on merge queue groups ([#632](https://github.com/intigraph/shantytown/issues/632)) ([60c5917](https://github.com/intigraph/shantytown/commit/60c59171bb2bcc069f75ef27dd8c099285404c0b))

## [0.17.0](https://github.com/intigraph/shantytown/compare/v0.16.0...v0.17.0) (2026-11-15)


### Features

* add duty registry controls to the stopped-owner sweep ([#605](https://github.com/intigraph/shantytown/issues/605)) ([f3ba98a](https://github.com/intigraph/shantytown/commit/f3ba98a87dfa9385cd874a95bc4f8e8176c6db8d))
* **inbox:** acknowledge and defer identical delivery content ([#618](https://github.com/intigraph/shantytown/issues/618)) ([1550b36](https://github.com/intigraph/shantytown/commit/1550b36a3bd00d9e8abd175296450900b51dc0cb))
* **jobs:** compile frozen read-only alert triage bindings ([#620](https://github.com/intigraph/shantytown/issues/620)) ([1c4e00e](https://github.com/intigraph/shantytown/commit/1c4e00e014b14398886c3ea22296f7ca113216d6))
* **jobs:** read explicit single-occurrence declarations ([#601](https://github.com/intigraph/shantytown/issues/601)) ([d2315cc](https://github.com/intigraph/shantytown/commit/d2315cc14a152bce264974d32331b10bcd48b379))
* **pr:** retire declared predecessors after verified publish ([#626](https://github.com/intigraph/shantytown/issues/626)) ([b48274a](https://github.com/intigraph/shantytown/commit/b48274aebded79b84b2a9bc5bd5df2300b07a8b3))
* **review:** reserve one reviewer on the seed ([#625](https://github.com/intigraph/shantytown/issues/625)) ([4aa2951](https://github.com/intigraph/shantytown/commit/4aa295157989aa734f0adaecdd2283f4408eeb41))
* **tend:** emit passive receipts for automatic context cycles ([#566](https://github.com/intigraph/shantytown/issues/566)) ([2e85dd1](https://github.com/intigraph/shantytown/commit/2e85dd1431ff41ab2d320b0e00c97eaa3682ae02))


### Bug Fixes

* **cycle:** isolate detached waiter from namespace shadowing ([#614](https://github.com/intigraph/shantytown/issues/614)) ([fabab2e](https://github.com/intigraph/shantytown/commit/fabab2e3330f65e3bd2f2fe30b4faa9a042f144a))
* **cycle:** preserve live replacements with unverified startup ([#609](https://github.com/intigraph/shantytown/issues/609)) ([310ee35](https://github.com/intigraph/shantytown/commit/310ee3542ea48688867ad21137b089c9e58dcce2))
* **deferrals:** return resumed work to the ranked pool ([#612](https://github.com/intigraph/shantytown/issues/612)) ([869d0f8](https://github.com/intigraph/shantytown/commit/869d0f81059333ddaeb8ac190b8096b562ef2f41))
* **duties:** connect stop and anchor to the duty registry ([#595](https://github.com/intigraph/shantytown/issues/595)) ([5b5bfca](https://github.com/intigraph/shantytown/commit/5b5bfcae03cee730f715353bb49a9098bc384fc5))
* **haul:** keep recorded CI waits quiet until their event ([#611](https://github.com/intigraph/shantytown/issues/611)) ([dbba83c](https://github.com/intigraph/shantytown/commit/dbba83cafdd5749b20c5ae82209ec4ff0e249e1e))
* **history:** verify recaptured layouts and retain predecessor bytes ([#603](https://github.com/intigraph/shantytown/issues/603)) ([219d85f](https://github.com/intigraph/shantytown/commit/219d85f7467c17ffbdba6c49335ae738a1e478e8))
* **inbox:** exclude message pointers from ready work and triage ([#556](https://github.com/intigraph/shantytown/issues/556)) ([8c8da28](https://github.com/intigraph/shantytown/commit/8c8da282af5690bc511e3723556c8840d8b5c27f))
* **jobs:** narrow protected alert triage to investigation ([#619](https://github.com/intigraph/shantytown/issues/619)) ([45024ac](https://github.com/intigraph/shantytown/commit/45024ac87cc04d19ca01c6d15bd629f31b430b3a))
* **knowledge:** separate CLI release bytes from strict summary witness ([#627](https://github.com/intigraph/shantytown/issues/627)) ([135c337](https://github.com/intigraph/shantytown/commit/135c3374901acda2c0e0002a9d80e77f4bfb6a0c))
* preserve unchanged Codex PATH symlinks at launch ([#624](https://github.com/intigraph/shantytown/issues/624)) ([5929998](https://github.com/intigraph/shantytown/commit/5929998a26b9d2bb7eb07af51e76f684e0422f4b))
* **provision:** preview tooling without graph instruction config ([#547](https://github.com/intigraph/shantytown/issues/547)) ([12195a8](https://github.com/intigraph/shantytown/commit/12195a8aada631440bebd982152c44c1f27990b0))
* **refill:** keep unused retained notes out of occupancy reads ([#629](https://github.com/intigraph/shantytown/issues/629)) ([529aad3](https://github.com/intigraph/shantytown/commit/529aad3f4eca362bf6ea92b2f121e0975db1d0d6))
* **refill:** reconcile terminal custody only for unheld native work ([#608](https://github.com/intigraph/shantytown/issues/608)) ([bfc8427](https://github.com/intigraph/shantytown/commit/bfc8427ad50a5c0cbdb14dbae3d69aa9c1cfc42c))
* **seeds:** fence deferral projections within one retry budget ([03bce89](https://github.com/intigraph/shantytown/commit/03bce8966cb35d41e7ebe73acb1002967cedfcc0))
* **seeds:** recover deferral snapshots within one deadline ([#610](https://github.com/intigraph/shantytown/issues/610)) ([03bce89](https://github.com/intigraph/shantytown/commit/03bce8966cb35d41e7ebe73acb1002967cedfcc0))
* **startup:** carry directive recall and verbatim capture instructions ([#622](https://github.com/intigraph/shantytown/issues/622)) ([8b8bf1d](https://github.com/intigraph/shantytown/commit/8b8bf1d675b62b0896d0c75a06f4585da98cb369))
* **tend:** batch stopped-owner pacing before automatic release ([49c2c98](https://github.com/intigraph/shantytown/commit/49c2c980664d0e52d67325e6746e136048ee4c23))
* **tend:** retain stopped-owner deferrals for the admin batch ([#628](https://github.com/intigraph/shantytown/issues/628)) ([49c2c98](https://github.com/intigraph/shantytown/commit/49c2c980664d0e52d67325e6746e136048ee4c23))
* **tmux:** preserve unknown hook evidence on macOS ([#600](https://github.com/intigraph/shantytown/issues/600)) ([6f7df5f](https://github.com/intigraph/shantytown/commit/6f7df5f55fc6447c41a0271fefe50a43045fc2c9))


### Code Refactoring

* **reminders:** share native receipt transport ([#599](https://github.com/intigraph/shantytown/issues/599)) ([6b8ab7d](https://github.com/intigraph/shantytown/commit/6b8ab7dfbadfd7b8066c6e59f416c25466c0f919))


### Tests

* retain parent-death decision samples ([#621](https://github.com/intigraph/shantytown/issues/621)) ([fd30ffc](https://github.com/intigraph/shantytown/commit/fd30ffc9024a9730875a88ec0abff09fcaf07f46))
* retain parent-death predicate samples at decision time ([fd30ffc](https://github.com/intigraph/shantytown/commit/fd30ffc9024a9730875a88ec0abff09fcaf07f46))

## [0.16.0](https://github.com/intigraph/shantytown/compare/v0.15.1...v0.16.0) (2026-11-14)


### Features

* **config:** add explicit escalation carrier configuration ([#584](https://github.com/intigraph/shantytown/issues/584)) ([faa61f5](https://github.com/intigraph/shantytown/commit/faa61f521cf7037a76d2e5aec4019b1ae910535f))
* **plate:** serve Now, then Next by rank, before the rest ([#575](https://github.com/intigraph/shantytown/issues/575)) ([d2e73bd](https://github.com/intigraph/shantytown/commit/d2e73bd6b688e129e37ef380485947e16b37e38e))
* **refill:** split pool capacity 20/60/20 across Now, Next and Later ([#577](https://github.com/intigraph/shantytown/issues/577)) ([6bccc8d](https://github.com/intigraph/shantytown/commit/6bccc8d7f1f502e12daba586d8fb6e47002924b4))
* **refill:** split pool capacity 20/60/20 across Now, Next and Later lanes ([6bccc8d](https://github.com/intigraph/shantytown/commit/6bccc8d7f1f502e12daba586d8fb6e47002924b4))


### Bug Fixes

* **context-hint:** an identityless Stop keeps the bound session ([#574](https://github.com/intigraph/shantytown/issues/574)) ([05c19ff](https://github.com/intigraph/shantytown/commit/05c19fffb807b87d59444fd33859a17eea9f364d))
* **context-hint:** an identityless Stop keeps the bound session (aegis-zxor) ([05c19ff](https://github.com/intigraph/shantytown/commit/05c19fffb807b87d59444fd33859a17eea9f364d))
* **cycle:** complete or withdraw an in-place self-cycle that cannot verify ([#573](https://github.com/intigraph/shantytown/issues/573)) ([5646631](https://github.com/intigraph/shantytown/commit/5646631bf428216390716a879296a86d24010101))
* **dispatch:** identify retained receipts in scope refusals ([#586](https://github.com/intigraph/shantytown/issues/586)) ([69939c8](https://github.com/intigraph/shantytown/commit/69939c843951b9199c57c696532b6c55db7d7681))
* **dispatch:** identify retained scope receipt and recovery commands ([69939c8](https://github.com/intigraph/shantytown/commit/69939c843951b9199c57c696532b6c55db7d7681))
* **dispatch:** recover late Codex consumption from native receipts ([9dad0c6](https://github.com/intigraph/shantytown/commit/9dad0c6e13d40e5df2198a34fa8e9d4cb7ad037c))
* **dispatch:** recover late Codex native submission proof ([#581](https://github.com/intigraph/shantytown/issues/581)) ([9dad0c6](https://github.com/intigraph/shantytown/commit/9dad0c6e13d40e5df2198a34fa8e9d4cb7ad037c))
* **haul:** keep CI and review waits in progress ([#602](https://github.com/intigraph/shantytown/issues/602)) ([2ff8a61](https://github.com/intigraph/shantytown/commit/2ff8a6115a9c61f33b404a14d258fe962b2c28ee))
* **job-slots:** preserve working slots in mixed inventories ([#598](https://github.com/intigraph/shantytown/issues/598)) ([a892a45](https://github.com/intigraph/shantytown/commit/a892a45c7d4c32ab2b67600ee6be279902fa4798))
* **memory:** use ordinary Quipu graph queries and atomic updates ([#616](https://github.com/intigraph/shantytown/issues/616)) ([820fe38](https://github.com/intigraph/shantytown/commit/820fe38bb2cd16f610eee8f679a1289af3df7446))
* preserve deploy reservations during stopped-owner sweeps ([#579](https://github.com/intigraph/shantytown/issues/579)) ([83323ee](https://github.com/intigraph/shantytown/commit/83323eeead6deae62851acf26817d3cba9b1f98d))
* **refill:** bound field batches for dense ready cohorts ([#587](https://github.com/intigraph/shantytown/issues/587)) ([78c1ab1](https://github.com/intigraph/shantytown/commit/78c1ab1864d6e819e11dbaf8132a856327454d7a))
* **refill:** count pending dispatches only for live members not already in hand ([#578](https://github.com/intigraph/shantytown/issues/578)) ([57dddbc](https://github.com/intigraph/shantytown/commit/57dddbc8e47fdb4ee68aaec6a52ad8249777f640))
* **repo:** make PR overlap checks advisory at creation ([#582](https://github.com/intigraph/shantytown/issues/582)) ([1ef8541](https://github.com/intigraph/shantytown/commit/1ef8541d487c9427bcfc3740755f0fa886f17241))
* resolve off-host leads for anchor and stop routing ([#583](https://github.com/intigraph/shantytown/issues/583)) ([4ac6612](https://github.com/intigraph/shantytown/commit/4ac66122cb6ab7c9a2233b1f07150303d1645c87))
* **resume:** observe assigned-harness cold launches after binding ([#607](https://github.com/intigraph/shantytown/issues/607)) ([c96be28](https://github.com/intigraph/shantytown/commit/c96be285f052ae5ec709137842240bea0b887ce1))
* **stats:** skip acknowledged unchanged lifecycle publication ([#597](https://github.com/intigraph/shantytown/issues/597)) ([c544183](https://github.com/intigraph/shantytown/commit/c5441836ceb57b385f73d57b839d71735c4c0059))
* **stop:** exclude UID-gated ephemeral capacity (aegis-xde) ([37645ff](https://github.com/intigraph/shantytown/commit/37645ff06f7cfece7b410f46b0f06552fb3fc561))
* **stop:** ignore ephemeral slots blocked by UID readiness ([#613](https://github.com/intigraph/shantytown/issues/613)) ([37645ff](https://github.com/intigraph/shantytown/commit/37645ff06f7cfece7b410f46b0f06552fb3fc561))
* **stop:** read the haul hook payload once ([#576](https://github.com/intigraph/shantytown/issues/576)) ([05fbabc](https://github.com/intigraph/shantytown/commit/05fbabc9e029d96fac5ec32587c3f16cf8101be2))
* **stop:** share roster reads across stop-event plate consumers ([#589](https://github.com/intigraph/shantytown/issues/589)) ([2016b46](https://github.com/intigraph/shantytown/commit/2016b460badce9ad5630af91c302ddd485f45b42))
* **stranded:** keep inbox pointers out of the owner census ([#568](https://github.com/intigraph/shantytown/issues/568)) ([dabc555](https://github.com/intigraph/shantytown/commit/dabc555fb56b294ebbc6f943988610f29a9d9c0f))
* **stranded:** keep inbox pointers out of the owner census (aegis-byt) ([dabc555](https://github.com/intigraph/shantytown/commit/dabc555fb56b294ebbc6f943988610f29a9d9c0f))
* **stranded:** make operator-stop release drain a stopped harness in one pass ([#569](https://github.com/intigraph/shantytown/issues/569)) ([99e8404](https://github.com/intigraph/shantytown/commit/99e8404b2674f7630a5e5a4b1e706fe3fddb1c83))
* **stranded:** release a stopped owner's work in priority order ([#571](https://github.com/intigraph/shantytown/issues/571)) ([853975c](https://github.com/intigraph/shantytown/commit/853975c0a95d9be87a01026d58150044d71d7c5d))
* **stranded:** release a stopped owner's work in priority order (aegis-byt) ([853975c](https://github.com/intigraph/shantytown/commit/853975c0a95d9be87a01026d58150044d71d7c5d))
* **stranded:** settle releases by governed read-back, reconcile unknowns, exclude DESK ([#572](https://github.com/intigraph/shantytown/issues/572)) ([435e9fe](https://github.com/intigraph/shantytown/commit/435e9fefebec741851a7da48143d932e8561724a))
* **tend:** batch stopped-owner pacing for the administrator ([#591](https://github.com/intigraph/shantytown/issues/591)) ([079fa1f](https://github.com/intigraph/shantytown/commit/079fa1fb27ce836cfd34e8bda88a209259339037))
* **tend:** recover stopped-owner census and tier existing release deadlines ([#594](https://github.com/intigraph/shantytown/issues/594)) ([4b422d9](https://github.com/intigraph/shantytown/commit/4b422d9e7d986dd5c87475b058bffad1ed0a5f0a))


### Performance Improvements

* **capacity:** avoid rich SDK history reads during admission ([#606](https://github.com/intigraph/shantytown/issues/606)) ([c916d7c](https://github.com/intigraph/shantytown/commit/c916d7c237db91601d46582ed5b34486d6b4ef62))
* **plate:** certify cached candidates across unrelated commits ([#592](https://github.com/intigraph/shantytown/issues/592)) ([48bb2a8](https://github.com/intigraph/shantytown/commit/48bb2a84b566cf107214057c4a5e1d05a928080d))
* **plate:** filter unsupported roster states before owner joins ([#580](https://github.com/intigraph/shantytown/issues/580)) ([41bbe61](https://github.com/intigraph/shantytown/commit/41bbe614d12057b582f70314cbb2e37fe2bff9dc))


### Documentation

* **stop:** clarify milestone dependencies and in-progress waits ([#615](https://github.com/intigraph/shantytown/issues/615)) ([9352203](https://github.com/intigraph/shantytown/commit/935220342d9219d26da493a46f2745f9bd5fecca))
* **stop:** distinguish milestone waits from date deferral ([9352203](https://github.com/intigraph/shantytown/commit/935220342d9219d26da493a46f2745f9bd5fecca))
* **work:** define alert causes and retained members ([#588](https://github.com/intigraph/shantytown/issues/588)) ([67c8105](https://github.com/intigraph/shantytown/commit/67c8105cd18990a546326cd0fe260a0d6d9d1e47))
* **work:** define graph-backed alert causes and retained members ([67c8105](https://github.com/intigraph/shantytown/commit/67c8105cd18990a546326cd0fe260a0d6d9d1e47))


### Tests

* **display:** capture parent-death survivor state ([#604](https://github.com/intigraph/shantytown/issues/604)) ([33345ef](https://github.com/intigraph/shantytown/commit/33345efa26f8beb162c673c4e5c5801217c09544))
* **storage:** distinguish link access time from history custody ([#590](https://github.com/intigraph/shantytown/issues/590)) ([ad9fddc](https://github.com/intigraph/shantytown/commit/ad9fddcd52e2a490291bae9856660373c574246f))

## [0.15.1](https://github.com/intigraph/shantytown/compare/v0.15.0...v0.15.1) (2026-11-10)


### Bug Fixes

* **provision:** verify registered legacy capture hook bytes ([#548](https://github.com/intigraph/shantytown/issues/548)) ([452c3f8](https://github.com/intigraph/shantytown/commit/452c3f8ba4680a7a9c41c6f2e5d6de9b563a50b3))

## [0.15.0](https://github.com/intigraph/shantytown/compare/v0.14.0...v0.15.0) (2026-11-10)


### Features

* add producer-owned recurring and evidence resume gates ([#538](https://github.com/intigraph/shantytown/issues/538)) ([2055533](https://github.com/intigraph/shantytown/commit/20555332da22ddf5dc20b6b85caee6732119556a))
* **backlog:** observe stored rank order in tend ([79442d8](https://github.com/intigraph/shantytown/commit/79442d890e54dd7b153508bc3560cee2a797a586))
* **backlog:** propose bounded stale-work reviews ([#525](https://github.com/intigraph/shantytown/issues/525)) ([bc6f60b](https://github.com/intigraph/shantytown/commit/bc6f60bdce980330fb8f0ba18280920bff8f9d7a))
* **backlog:** propose bounded stale-work reviews (aegis-n1z9) ([bc6f60b](https://github.com/intigraph/shantytown/commit/bc6f60bdce980330fb8f0ba18280920bff8f9d7a))
* **backlog:** rank observed deferrals through a versioned query ([01f983b](https://github.com/intigraph/shantytown/commit/01f983b40f72292ded1420efe08b506499e32513))
* **crew:** add isolated shared display cache primitive ([#530](https://github.com/intigraph/shantytown/issues/530)) ([f909de3](https://github.com/intigraph/shantytown/commit/f909de3e3ba445946545dd673f94edea1de2d0fd))
* **crew:** expose explicit display snapshots on current protocol ([#554](https://github.com/intigraph/shantytown/issues/554)) ([87ae303](https://github.com/intigraph/shantytown/commit/87ae3033ff0ef6c209273df3a42e7a4972275e00))
* **crew:** isolate display protocol on current main ([#553](https://github.com/intigraph/shantytown/issues/553)) ([1434678](https://github.com/intigraph/shantytown/commit/1434678d66dd2ff02d8c519097adbb721763e2b9))
* **cycle:** own runtime update replacement at idle ([#550](https://github.com/intigraph/shantytown/issues/550)) ([8f792ab](https://github.com/intigraph/shantytown/commit/8f792ab7fadc9185b0737051b97b4c15a8edfc41))
* **intake:** accept explicit task deadlines ([#524](https://github.com/intigraph/shantytown/issues/524)) ([897afef](https://github.com/intigraph/shantytown/commit/897afef9f8117dfa04c4c1cebdcf88bc0347969f))
* rank observed deferral lower bounds through a v2 query (aegis-n1z9) ([d8fb8ab](https://github.com/intigraph/shantytown/commit/d8fb8ab139d9540598e3bff6936f5d7d301aba45))
* **spec:** distinguish emitted notices from accepted harness input ([#545](https://github.com/intigraph/shantytown/issues/545)) ([ea5608b](https://github.com/intigraph/shantytown/commit/ea5608bcaedd7405c7815b708b576e0f4d8f65ae))
* **tracker:** preserve UNKNOWN in structured operation results ([#546](https://github.com/intigraph/shantytown/issues/546)) ([195a7ef](https://github.com/intigraph/shantytown/commit/195a7ef3f8683353cfd5ea7b3357e4b1b50950fe))


### Bug Fixes

* **backlog:** validate v2 metadata in tend observations ([d8d6d8c](https://github.com/intigraph/shantytown/commit/d8d6d8c75c660dff6cac5d3ad502f9f3a595461a))
* bind dispatch and assignment to one acknowledged receipt ([#539](https://github.com/intigraph/shantytown/issues/539)) ([0445180](https://github.com/intigraph/shantytown/commit/0445180151e1ef5117e1ccdccfeef4c194a5f71f))
* **cycle:** import fleet census in runtime replacement sweep ([#560](https://github.com/intigraph/shantytown/issues/560)) ([6906320](https://github.com/intigraph/shantytown/commit/6906320da6e0b36a27cddacccafb37a9fbb42cd1))
* **cycle:** verify new session evidence before completing a soft cycle ([#540](https://github.com/intigraph/shantytown/issues/540)) ([e3df411](https://github.com/intigraph/shantytown/commit/e3df4110a450c37f0f369cc4a306a969694e013b))
* **defer:** match full commit targets to serving identity ([#559](https://github.com/intigraph/shantytown/issues/559)) ([1ccf046](https://github.com/intigraph/shantytown/commit/1ccf0463a726d6caab579f2d51b0556d68e9201c))
* **defer:** preserve admitted operation priority ([#551](https://github.com/intigraph/shantytown/issues/551)) ([e12842d](https://github.com/intigraph/shantytown/commit/e12842d9b6bc36becbda133de4ae0cbd0b66edc4))
* **defer:** preserve admitted operation priority (aegis-ai2) ([e12842d](https://github.com/intigraph/shantytown/commit/e12842d9b6bc36becbda133de4ae0cbd0b66edc4))
* **deferrals:** exclude closed items before pacing gate reads ([ae6a2f1](https://github.com/intigraph/shantytown/commit/ae6a2f1d6bc79d2ae5c7aaa54af23726c4678927))
* **deferrals:** retain per-recipient delivery diagnostics ([#549](https://github.com/intigraph/shantytown/issues/549)) ([2f889a2](https://github.com/intigraph/shantytown/commit/2f889a20bdda611609edeb6f7f2f0f0dc31ebfae))
* **deferrals:** skip terminal items before pacing checks ([#563](https://github.com/intigraph/shantytown/issues/563)) ([ae6a2f1](https://github.com/intigraph/shantytown/commit/ae6a2f1d6bc79d2ae5c7aaa54af23726c4678927))
* **delivery:** retain and surface idle Codex queues ([#542](https://github.com/intigraph/shantytown/issues/542)) ([dbdce03](https://github.com/intigraph/shantytown/commit/dbdce031b1f4f776251122eb69d265ecadc23bc2))
* **dispatch:** complete retained native submission receipts without resend ([#552](https://github.com/intigraph/shantytown/issues/552)) ([0fb0cdc](https://github.com/intigraph/shantytown/commit/0fb0cdc09135ee7492b2565cd1330bf89b58fc77))
* **dispatch:** explicitly supersede fenced uncertain receipts ([#544](https://github.com/intigraph/shantytown/issues/544)) ([5be80e0](https://github.com/intigraph/shantytown/commit/5be80e0d9351dad12eb8445f72c3d2b73da8d4a6))
* **dispatch:** observe native submission on initial bound send ([#564](https://github.com/intigraph/shantytown/issues/564)) ([165e24e](https://github.com/intigraph/shantytown/commit/165e24e7379d23d76539920cb46bb6a24e6451b4))
* **dispatch:** retire prepared receipts without replaying them ([#558](https://github.com/intigraph/shantytown/issues/558)) ([8e7bc12](https://github.com/intigraph/shantytown/commit/8e7bc12e2af426ce19d00461e0e61a7b80f0d764))
* exclude ASK decisions from priority comparisons ([d373d2f](https://github.com/intigraph/shantytown/commit/d373d2f200beff125b62aeff4ce258596c74b0ef))
* exclude ASK decisions from priority ranking advisories ([#529](https://github.com/intigraph/shantytown/issues/529)) ([d373d2f](https://github.com/intigraph/shantytown/commit/d373d2f200beff125b62aeff4ce258596c74b0ef))
* **hooks:** report missing store as cannot tell ([#555](https://github.com/intigraph/shantytown/issues/555)) ([6c6da5c](https://github.com/intigraph/shantytown/commit/6c6da5cf96076bfe3e88c01e98a12fb1656735b9))
* **launch:** keep confirmed startup delivery after terminal scrolling ([#543](https://github.com/intigraph/shantytown/issues/543)) ([eafa6b4](https://github.com/intigraph/shantytown/commit/eafa6b46d151aa4338f555eabd1f8d5c3b9a160e))
* **launch:** retain exact startup receipt after terminal scrolling ([eafa6b4](https://github.com/intigraph/shantytown/commit/eafa6b46d151aa4338f555eabd1f8d5c3b9a160e))
* queue the first message on busy Codex panes ([#526](https://github.com/intigraph/shantytown/issues/526)) ([dbf3ca8](https://github.com/intigraph/shantytown/commit/dbf3ca83495c66dabc2765eff7efae3b27877d22))
* recognize busy Codex panes above queued inputs ([#565](https://github.com/intigraph/shantytown/issues/565)) ([2f3c720](https://github.com/intigraph/shantytown/commit/2f3c7207bc8880efb2d6f95931c80b85b0e5a67b))
* refuse mixed-validity deferral fact conflicts (aegis-n1z9) ([b21dad8](https://github.com/intigraph/shantytown/commit/b21dad80114356857b30f7a5eeab7001992abeb4))
* **stranded:** release work held by explicitly stopped owners ([#562](https://github.com/intigraph/shantytown/issues/562)) ([e525842](https://github.com/intigraph/shantytown/commit/e525842a0dc3c78d49ee07f839aa10d4cab0db5e))
* **tend:** reserve reminder service before slow cycle work ([#536](https://github.com/intigraph/shantytown/issues/536)) ([908bf70](https://github.com/intigraph/shantytown/commit/908bf707f92a8da00ca2affb85788f8f73274179))


### Documentation

* align tend rank guidance with the v2 consumer ([#537](https://github.com/intigraph/shantytown/issues/537)) ([9b08512](https://github.com/intigraph/shantytown/commit/9b08512c078632eb54406fd1d6027aeb9f800fc1))
* **backlog:** bind pickup instructions to the v2 query ([0010232](https://github.com/intigraph/shantytown/commit/00102325f5927b3459943af9efc005e7cf366384))
* **backlog:** require the matching v2 query before pickup activation ([16c2c18](https://github.com/intigraph/shantytown/commit/16c2c1855485af64fc9816359c6014693f29bf44))
* explain work scope and measured budget controls ([#541](https://github.com/intigraph/shantytown/issues/541)) ([b5571a9](https://github.com/intigraph/shantytown/commit/b5571a9c0ffe0f82010989ca8645d004db20f8a2))
* name the v2 query in tend guidance ([9b08512](https://github.com/intigraph/shantytown/commit/9b08512c078632eb54406fd1d6027aeb9f800fc1))


### Tests

* **display:** handle process exit during proc stat read ([7852a0d](https://github.com/intigraph/shantytown/commit/7852a0dc84ce4c194cd6868d38064f65e409e9e9))
* **display:** tolerate process exit during proc stat read ([#557](https://github.com/intigraph/shantytown/issues/557)) ([7852a0d](https://github.com/intigraph/shantytown/commit/7852a0dc84ce4c194cd6868d38064f65e409e9e9))


### Continuous Integration

* notify homebrew tap on published release ([#561](https://github.com/intigraph/shantytown/issues/561)) ([24473ab](https://github.com/intigraph/shantytown/commit/24473ab23f43c22c9049cc185cbd7dd1cf757fa6))
* notify homebrew tap on published release (aegis-em2) ([24473ab](https://github.com/intigraph/shantytown/commit/24473ab23f43c22c9049cc185cbd7dd1cf757fa6))

## [0.14.0](https://github.com/intigraph/shantytown/compare/v0.13.1...v0.14.0) (2026-11-08)


### Features

* **backlog:** rank completed-anchor worker pickup ([#522](https://github.com/intigraph/shantytown/issues/522)) ([895d653](https://github.com/intigraph/shantytown/commit/895d653b26ca3a7a89016c6f9786b34d9dcc6c33))


### Bug Fixes

* **haul:** keep deployment operations out of ordinary claims ([#521](https://github.com/intigraph/shantytown/issues/521)) ([aa70e7a](https://github.com/intigraph/shantytown/commit/aa70e7a09c4cd84de03fc45866f93e777e20f809))
* **launch:** require observed startup delivery before success ([#520](https://github.com/intigraph/shantytown/issues/520)) ([d0e8899](https://github.com/intigraph/shantytown/commit/d0e8899ae8bf8553637e9859baae6bb4bb918338))
* **notify:** route ordinary deferral events to owners first ([#519](https://github.com/intigraph/shantytown/issues/519)) ([9690692](https://github.com/intigraph/shantytown/commit/9690692238091e1488ad11dc3a03df6df373059b))

## [0.13.1](https://github.com/intigraph/shantytown/compare/v0.13.0...v0.13.1) (2026-11-07)


### Bug Fixes

* **test:** declare YAML parser in test extra ([#517](https://github.com/intigraph/shantytown/issues/517)) ([c70195d](https://github.com/intigraph/shantytown/commit/c70195d384eb552ce09cdebb67bc7e1d3cb2182d))

## [0.13.0](https://github.com/intigraph/shantytown/compare/v0.12.0...v0.13.0) (2026-11-07)


### Features

* **context:** run exact item retrieval before semantic search ([#516](https://github.com/intigraph/shantytown/issues/516)) ([57c1637](https://github.com/intigraph/shantytown/commit/57c16376c0decb37b5033ec611495eb85e428af3))


### Bug Fixes

* **advisory:** keep the selected tracker for create advisories and report coverage ([#479](https://github.com/intigraph/shantytown/issues/479)) ([4b8f8d5](https://github.com/intigraph/shantytown/commit/4b8f8d5a37c8b53f9221674a6fb19ade031887b6))
* **cycle:** use bounded cache evidence for handoff advice ([#477](https://github.com/intigraph/shantytown/issues/477)) ([d0e9b05](https://github.com/intigraph/shantytown/commit/d0e9b05cc3ada1e32e4d48b100e60316500f9abd))
* **harness:** carry the declared Seeds actor to child tools ([#505](https://github.com/intigraph/shantytown/issues/505)) ([bfaab42](https://github.com/intigraph/shantytown/commit/bfaab425342122f629f1c1d1b7d983e8599b329d))
* **history:** preserve relocated archive citation links ([#497](https://github.com/intigraph/shantytown/issues/497)) ([8181b7f](https://github.com/intigraph/shantytown/commit/8181b7f8e8575b703f5efc8b34b83d53e706d0bf))
* use lean priority rows for dispatch advice ([#503](https://github.com/intigraph/shantytown/issues/503)) ([4d24384](https://github.com/intigraph/shantytown/commit/4d2438471b199564080818c360f8652ab44035db))


### Continuous Integration

* cancel superseded installer and identity PR runs ([#499](https://github.com/intigraph/shantytown/issues/499)) ([c8275f4](https://github.com/intigraph/shantytown/commit/c8275f4dcedd2bfd20789f1baffcd78e25793f62))

## [0.12.0](https://github.com/intigraph/shantytown/compare/v0.11.1...v0.12.0) (2026-11-07)


### Features

* **context:** add administrator preparation milestones ([#496](https://github.com/intigraph/shantytown/issues/496)) ([1c22ced](https://github.com/intigraph/shantytown/commit/1c22ced58b0345ebdd56bdf4fbab1be0e11a5f9a))
* **context:** add exact work-item evidence reader ([936e116](https://github.com/intigraph/shantytown/commit/936e116ce1c686ce9c359944f935ea16a4c49f39))
* **context:** read exact work-item evidence before semantic search ([#509](https://github.com/intigraph/shantytown/issues/509)) ([936e116](https://github.com/intigraph/shantytown/commit/936e116ce1c686ce9c359944f935ea16a4c49f39))
* **defer:** register bounded forge and controller resume events ([#495](https://github.com/intigraph/shantytown/issues/495)) ([2bd929f](https://github.com/intigraph/shantytown/commit/2bd929f85aaedc9afcb28ebdb0c9cc73e3bae1dc))
* **harness:** add experimental Antigravity worker and review adapter ([#481](https://github.com/intigraph/shantytown/issues/481)) ([0489a18](https://github.com/intigraph/shantytown/commit/0489a18d5e7ad914d1d0339e1e7dca7248b626b9))
* **work:** preserve explicit item revision fences and structured update outcomes ([#468](https://github.com/intigraph/shantytown/issues/468)) ([3e5aa09](https://github.com/intigraph/shantytown/commit/3e5aa09852c051444384b44399b44fd2449beff1))
* **work:** resume deferrals from observed cold launches ([#489](https://github.com/intigraph/shantytown/issues/489)) ([b316b1e](https://github.com/intigraph/shantytown/commit/b316b1e2c9feed5bcc53e0a491896f0ee343815d))


### Bug Fixes

* **crew:** fuse roster status admission with candidate reads ([#511](https://github.com/intigraph/shantytown/issues/511)) ([441292b](https://github.com/intigraph/shantytown/commit/441292b025999746e35d43b7a87c75790fa5c231))
* **cycle:** count Claude shells from the process tree when the footer is truncated ([#514](https://github.com/intigraph/shantytown/issues/514)) ([5c55cdf](https://github.com/intigraph/shantytown/commit/5c55cdf0eda568ce83cc6e6dec9d14b3619fe1d0))
* **deferrals:** escalate unchanged owner waits after 72 hours ([#492](https://github.com/intigraph/shantytown/issues/492)) ([f9941a3](https://github.com/intigraph/shantytown/commit/f9941a35a914ec925a8d2226aade3dcb79b124b8))
* **inbox:** bound stopped-owner receipt reconciliation ([#512](https://github.com/intigraph/shantytown/issues/512)) ([27efd7b](https://github.com/intigraph/shantytown/commit/27efd7b4d4a3e71c1faf5500e59d30a84359a584))
* **inbox:** preserve old unread mail across all live windows ([#494](https://github.com/intigraph/shantytown/issues/494)) ([9fddefb](https://github.com/intigraph/shantytown/commit/9fddefbee23f4d40e06552efefc52ed2f26a4126))
* **metrics:** carry validated Desire Path configuration across harnesses ([#321](https://github.com/intigraph/shantytown/issues/321)) ([39f4bf9](https://github.com/intigraph/shantytown/commit/39f4bf93a956c57a1b7a7ec7f42be3a46cb4a076))
* qualify receipts past unrelated large history events ([#513](https://github.com/intigraph/shantytown/issues/513)) ([1cb3d48](https://github.com/intigraph/shantytown/commit/1cb3d48d2759afdf6f7e551e251d36cc1a9feeec))
* **refill:** reconcile an uncertain dispatch from its native receipt ([#507](https://github.com/intigraph/shantytown/issues/507)) ([44b46a2](https://github.com/intigraph/shantytown/commit/44b46a28ed6a49cab4a8406b8b372625e2c60862))
* **resume:** read Desire Path version with its native command ([#498](https://github.com/intigraph/shantytown/issues/498)) ([b4ea379](https://github.com/intigraph/shantytown/commit/b4ea379842f4d2c7db5a923c5e5569f982f1150e))
* **scrub:** distinguish package versions from private addresses ([#490](https://github.com/intigraph/shantytown/issues/490)) ([47de4d2](https://github.com/intigraph/shantytown/commit/47de4d2dabbe9608422373f223aadabd3887f3a8))
* **seeds:** fence owner projections and repair changed fields ([#478](https://github.com/intigraph/shantytown/issues/478)) ([37d837b](https://github.com/intigraph/shantytown/commit/37d837b75009004876a0be1f4011c5b6320afd9d))
* **startup:** include stack and Camayoc orientation ([#500](https://github.com/intigraph/shantytown/issues/500)) ([834b881](https://github.com/intigraph/shantytown/commit/834b8811c4ceafe8f58d425f384ee902590db369))
* **tend:** bound optional source maintenance during recovery ([#475](https://github.com/intigraph/shantytown/issues/475)) ([9c34f99](https://github.com/intigraph/shantytown/commit/9c34f992f2abb4844c28b9a623b6ab85e1d68c50))
* **tooling:** resolve skill source roots per deployment ([#502](https://github.com/intigraph/shantytown/issues/502)) ([5b38df8](https://github.com/intigraph/shantytown/commit/5b38df835c70ec3b403c0f5b4a6a1a391b2c8766))
* **triage:** read wrapped Codex busy queue composers ([#493](https://github.com/intigraph/shantytown/issues/493)) ([a2afbdf](https://github.com/intigraph/shantytown/commit/a2afbdf4660908757245f349b826d5707c6e22f9))
* use bounded native fields for deferral verification ([#504](https://github.com/intigraph/shantytown/issues/504)) ([0d9fbe9](https://github.com/intigraph/shantytown/commit/0d9fbe9a736f0c4febab814acd44a23344c29a86))
* **uta:** preserve failures for unobserved typed gates ([#508](https://github.com/intigraph/shantytown/issues/508)) ([6c52e0b](https://github.com/intigraph/shantytown/commit/6c52e0ba54cca8beb1b9a6a697686f06da4fd6e8))
* **uta:** read native forge CI and rotate bounded observations ([17b98d4](https://github.com/intigraph/shantytown/commit/17b98d43ccc741d83aa7bb7f8c3a706a1f408105))
* **uta:** read native forge CI within fair observation budgets ([#501](https://github.com/intigraph/shantytown/issues/501)) ([17b98d4](https://github.com/intigraph/shantytown/commit/17b98d43ccc741d83aa7bb7f8c3a706a1f408105))
* **uta:** resume budget-skipped tend sweeps fairly ([#506](https://github.com/intigraph/shantytown/issues/506)) ([fa4d7e0](https://github.com/intigraph/shantytown/commit/fa4d7e08e1ae25c9da160553b463afeb99a1baa2))
* **work:** retain actual close refusal diagnostics ([#510](https://github.com/intigraph/shantytown/issues/510)) ([39259b5](https://github.com/intigraph/shantytown/commit/39259b59427d525ebf62476a5950c062b04b50e7))

## [0.11.1](https://github.com/intigraph/shantytown/compare/v0.11.0...v0.11.1) (2026-11-05)


### Bug Fixes

* **identity:** preserve physical host across private display namespaces ([#470](https://github.com/intigraph/shantytown/issues/470)) ([e184213](https://github.com/intigraph/shantytown/commit/e1842131b3198012d8f856b88aa7fb6bfef65d27))

## [0.11.0](https://github.com/intigraph/shantytown/compare/v0.10.0...v0.11.0) (2026-11-05)


### Features

* **cost:** attribute unattributed spend to the held item, as inferred ([#443](https://github.com/intigraph/shantytown/issues/443)) ([f25d644](https://github.com/intigraph/shantytown/commit/f25d64485e569c0d4f59baefd08908243841dbec))
* **cost:** attribute unattributed spend to the held item, as inferred (aegis-59jx) ([f25d644](https://github.com/intigraph/shantytown/commit/f25d64485e569c0d4f59baefd08908243841dbec))
* **cost:** display priced coverage and discover durable Codex usage ([4a16b4c](https://github.com/intigraph/shantytown/commit/4a16b4c1a1d1b3628cf15d007aaf11c414fedfb9))
* **cost:** show dollar coverage and discover durable Codex usage ([#454](https://github.com/intigraph/shantytown/issues/454)) ([4a16b4c](https://github.com/intigraph/shantytown/commit/4a16b4c1a1d1b3628cf15d007aaf11c414fedfb9))
* **identity:** carry protected CA config through isolated jobs ([#486](https://github.com/intigraph/shantytown/issues/486)) ([6a381cf](https://github.com/intigraph/shantytown/commit/6a381cfe8a5dd52ed9475996b87abeac81a6b604))
* **inbox:** [inbox] store = "message-graph": new mail to message windows, not seeds ([#438](https://github.com/intigraph/shantytown/issues/438)) ([e126d6d](https://github.com/intigraph/shantytown/commit/e126d6d61415d3f8cf386caf6ff69ba37ec28d4b))
* require mounted storage for configured Codex sessions ([#376](https://github.com/intigraph/shantytown/issues/376)) ([1a20bda](https://github.com/intigraph/shantytown/commit/1a20bdab1cf08e2b3e873bd76c96be06c103b101))
* **work:** recover open work from measured stopped owners ([#446](https://github.com/intigraph/shantytown/issues/446)) ([fb33e64](https://github.com/intigraph/shantytown/commit/fb33e641c3ded75d8ea569d5d0413325cec6afeb))


### Bug Fixes

* **defer:** require event backstops and retain owner reminders ([#476](https://github.com/intigraph/shantytown/issues/476)) ([59274a7](https://github.com/intigraph/shantytown/commit/59274a71de00829932cd0f80e26182a2476a2376))
* deliver routine batches using exact inbox receipts ([#487](https://github.com/intigraph/shantytown/issues/487)) ([dd11e1c](https://github.com/intigraph/shantytown/commit/dd11e1ce4a1bb63988e3df457a842cb743ea5222))
* **delivery:** retain terminal custody evidence and unresolved notices ([#457](https://github.com/intigraph/shantytown/issues/457)) ([cd43f01](https://github.com/intigraph/shantytown/commit/cd43f01d4578cfa685d35d51d92609b0543fc345))
* **dream:** scope the admission read to live worker plates ([#474](https://github.com/intigraph/shantytown/issues/474)) ([9697c75](https://github.com/intigraph/shantytown/commit/9697c7514e6cbab26b1743f8d79ee7d125525253))
* **feed:** scope an unreadable gate to its owner, not the whole fleet ([#484](https://github.com/intigraph/shantytown/issues/484)) ([f160693](https://github.com/intigraph/shantytown/commit/f160693613dc2c71744ff6fa5bccfaa52c4f51d7))
* **governor:** transfer ceiling-held work across harnesses ([#467](https://github.com/intigraph/shantytown/issues/467)) ([94d15ff](https://github.com/intigraph/shantytown/commit/94d15ffd67de4de8a93d9adb71ac4fd297360b58))
* **guard:** separate persistent coverage from producer scratch clones ([#485](https://github.com/intigraph/shantytown/issues/485)) ([604b880](https://github.com/intigraph/shantytown/commit/604b88058719c82e72c920ec615594ae668d9012))
* read queued routine inbox receipts without full enumeration ([dd11e1c](https://github.com/intigraph/shantytown/commit/dd11e1ce4a1bb63988e3df457a842cb743ea5222))
* use current stack names and retain legacy compatibility ([#483](https://github.com/intigraph/shantytown/issues/483)) ([05a8a94](https://github.com/intigraph/shantytown/commit/05a8a943464da76149b2eb1d08d41ecb9c893627))


### Documentation

* **readme:** embed the hero and a non-writing crew preview ([#419](https://github.com/intigraph/shantytown/issues/419)) ([17b6798](https://github.com/intigraph/shantytown/commit/17b6798a15e0607b56f9a0de94606b6e2ddbfcc5))

## [0.10.0](https://github.com/intigraph/shantytown/compare/v0.9.1...v0.10.0) (2026-11-05)


### Features

* **cycle:** prefer process replacement for installed CLI updates ([#463](https://github.com/intigraph/shantytown/issues/463)) ([551f966](https://github.com/intigraph/shantytown/commit/551f9660975df58cd50cdb972557d9d43e10feb1))
* **input:** retain bounded composer observation evidence ([#432](https://github.com/intigraph/shantytown/issues/432)) ([108b17e](https://github.com/intigraph/shantytown/commit/108b17e0900d6e311372840e6e37cfcd1bcb7260))
* **jobs:** delegate the local evaluator explicitly to Chaski ([#462](https://github.com/intigraph/shantytown/issues/462)) ([00aeb88](https://github.com/intigraph/shantytown/commit/00aeb887d5ec2f8575283bd1c8eca5bbf09aa795))
* **notify:** add a finite targeted unlock reaction seam ([#471](https://github.com/intigraph/shantytown/issues/471)) ([ee7bf0a](https://github.com/intigraph/shantytown/commit/ee7bf0a2265319967c2a042b149703d8b6346706))
* **rank:** derive bands from measured gates and isolate semantic evaluation ([#466](https://github.com/intigraph/shantytown/issues/466)) ([64176a5](https://github.com/intigraph/shantytown/commit/64176a59703efce5487285de626fa82249800e4c))
* **rank:** governed board proposals with a quarantined Jev benchmark ([#456](https://github.com/intigraph/shantytown/issues/456)) ([023868b](https://github.com/intigraph/shantytown/commit/023868baafd9cc36ae49dfc5654110ac8b20b9d1))
* **share:** publish pendant entities under w3id.org/intigraph names ([#450](https://github.com/intigraph/shantytown/issues/450)) ([17010a5](https://github.com/intigraph/shantytown/commit/17010a52a4aab0eebc62607a0d4f9d1931b0f94f))


### Bug Fixes

* bind repository shares to pinned providers and native seals ([#480](https://github.com/intigraph/shantytown/issues/480)) ([a93335d](https://github.com/intigraph/shantytown/commit/a93335d37caad89e8007d0a711de9166d4dd0a0a))
* **comments:** retain terminal SDK errors after warnings ([#455](https://github.com/intigraph/shantytown/issues/455)) ([7923c5c](https://github.com/intigraph/shantytown/commit/7923c5cfc68057406a39c4aee6479f6e509954bf))
* **context:** nudge every role before handoff and repeat advice ([#460](https://github.com/intigraph/shantytown/issues/460)) ([f7b3b34](https://github.com/intigraph/shantytown/commit/f7b3b346a2494fb43d77cf749a5f59ed1defbdf5))
* **cost:** one missing or unreadable item no longer aborts the cost report ([#441](https://github.com/intigraph/shantytown/issues/441)) ([202c6b0](https://github.com/intigraph/shantytown/commit/202c6b0edaef10dfdfd9dd869e3738e9877c207b))
* **cycle:** cut redundant checkpoint round trips ([#453](https://github.com/intigraph/shantytown/issues/453)) ([2981a4e](https://github.com/intigraph/shantytown/commit/2981a4ebc808356d5aef9ff600c606ac7bdbcc71))
* **cycle:** let pending self-cycles reach idle ([#472](https://github.com/intigraph/shantytown/issues/472)) ([ca80682](https://github.com/intigraph/shantytown/commit/ca80682f096aba9a604ccaa872750339969c63e8))
* **harness:** preserve per-harness browser preferences and model selections ([#458](https://github.com/intigraph/shantytown/issues/458)) ([b06d1ec](https://github.com/intigraph/shantytown/commit/b06d1ec51c2a4ba3c003bf9618b6386ce369d19b))
* **hooks:** encode resume briefs as SessionStart context ([#473](https://github.com/intigraph/shantytown/issues/473)) ([577f64f](https://github.com/intigraph/shantytown/commit/577f64fb64e6da5e3a8754c5c7908839ea05d6b2))
* **rank:** preserve Unicode scalars in quarantine Turtle ([#465](https://github.com/intigraph/shantytown/issues/465)) ([67cf0a4](https://github.com/intigraph/shantytown/commit/67cf0a4c46bf31ded4920ed39eac195c7e036a96))
* **rank:** require explicit host placement for local owner probes ([#464](https://github.com/intigraph/shantytown/issues/464)) ([087c9f9](https://github.com/intigraph/shantytown/commit/087c9f9b153bb87defd63e95275a19b7b7c051af))
* **remote:** report discovery limits without inventing phone identity ([#469](https://github.com/intigraph/shantytown/issues/469)) ([db4561f](https://github.com/intigraph/shantytown/commit/db4561f60a5ccbbd51673248ec64e36332f84d5f))
* **tend:** compact ranking digest and suppress unchanged logs ([#461](https://github.com/intigraph/shantytown/issues/461)) ([8ee0f7e](https://github.com/intigraph/shantytown/commit/8ee0f7eaa1bd453838e2a4df69a5eea83673449e))
* **tend:** ranking check pages only for an unowned P0 ([bccb036](https://github.com/intigraph/shantytown/commit/bccb036cd65183cc16f79a2c56fe24419565afbe))
* **tend:** ranking check pages the administrator only for an unowned P0 (aegis-2inj) ([bccb036](https://github.com/intigraph/shantytown/commit/bccb036cd65183cc16f79a2c56fe24419565afbe))
* **tend:** unknown board counts are logged, not paged ([#452](https://github.com/intigraph/shantytown/issues/452)) ([4270087](https://github.com/intigraph/shantytown/commit/42700874c0ef2207b54caaea619ff9bd5e8f7096))
* **worktree:** refuse --gc on a relocated worktree; report partial deletes as damage ([#459](https://github.com/intigraph/shantytown/issues/459)) ([9f3d233](https://github.com/intigraph/shantytown/commit/9f3d233c874bcff072a97d426e5e05f7b9cad15f))

## [0.9.1](https://github.com/intigraph/shantytown/compare/v0.9.0...v0.9.1) (2026-11-03)


### Bug Fixes

* **deferrals:** start field reads below the structural limit ([#444](https://github.com/intigraph/shantytown/issues/444)) ([02216eb](https://github.com/intigraph/shantytown/commit/02216ebf2acf9377204c571356578a80eaf25c5a))
* **deferrals:** start field reads below the structural limit ([02216eb](https://github.com/intigraph/shantytown/commit/02216ebf2acf9377204c571356578a80eaf25c5a))
* **owned-work:** stop putting a review deadline on immutable lifecycle observations ([#448](https://github.com/intigraph/shantytown/issues/448)) ([3f29f25](https://github.com/intigraph/shantytown/commit/3f29f2577beedd802ef69f7ef55161f2a1c012ac))

## [0.9.0](https://github.com/intigraph/shantytown/compare/v0.8.0...v0.9.0) (2026-11-02)


### Features

* **agent:** signed Quipu verdicts replace GitHub approvals for the guarded merge ([#408](https://github.com/intigraph/shantytown/issues/408)) ([3fa8886](https://github.com/intigraph/shantytown/commit/3fa8886f637971b430d7c953bd0de01e307cad3c))
* **agent:** st agent spawn --ephemeral — supervised one-job agents ([#406](https://github.com/intigraph/shantytown/issues/406)) ([6ae820e](https://github.com/intigraph/shantytown/commit/6ae820ee7e41627e6bb304a31613e4a6331d2085))
* **cli:** st prime per the stack prime contract ([#409](https://github.com/intigraph/shantytown/issues/409)) ([214223a](https://github.com/intigraph/shantytown/commit/214223a4875e5ee45939da4904335496f19b3979))
* **cycle:** accept independently verified bundle custody ([#435](https://github.com/intigraph/shantytown/issues/435)) ([9c292d1](https://github.com/intigraph/shantytown/commit/9c292d10d2ba12ac6fc25d8cbf4dec8cb3e4964f))
* **jobs:** stage protected per-job UID launch and lifecycle ([#421](https://github.com/intigraph/shantytown/issues/421)) ([e7fcee4](https://github.com/intigraph/shantytown/commit/e7fcee4ec1ee500df29126eb0660979541922111))
* **stop-policy:** ruling-without-record stop check, off by default ([#414](https://github.com/intigraph/shantytown/issues/414)) ([64851f2](https://github.com/intigraph/shantytown/commit/64851f2ff51f50182901e155457fef94eae3e79c))
* **stop:** block the administrator on a startable P0 plate (rank 2a) ([#405](https://github.com/intigraph/shantytown/issues/405)) ([d877948](https://github.com/intigraph/shantytown/commit/d87794882722287475636b3447fbc68309bb9417))
* **work:** hold automatic feeds while keeping an agent live ([#279](https://github.com/intigraph/shantytown/issues/279)) ([34e071d](https://github.com/intigraph/shantytown/commit/34e071d461c9fdc041db9d49c1d0f3cfe650e2da))


### Bug Fixes

* **admin-inbox:** retain one recipient's rows when its unread read fails ([#426](https://github.com/intigraph/shantytown/issues/426)) ([7510e04](https://github.com/intigraph/shantytown/commit/7510e04d678235a4b3b56bdf7faa907cf49feb1c))
* **admin-inbox:** retain one recipient's rows when its unread read fails ([7510e04](https://github.com/intigraph/shantytown/commit/7510e04d678235a4b3b56bdf7faa907cf49feb1c))
* **advise-signing:** read the optional policy from the macOS operator directory ([#424](https://github.com/intigraph/shantytown/issues/424)) ([f423871](https://github.com/intigraph/shantytown/commit/f4238717cfce0da0a3384b9976a13b2b928f9656))
* **advise-signing:** read the optional policy from the macOS operator directory ([f423871](https://github.com/intigraph/shantytown/commit/f4238717cfce0da0a3384b9976a13b2b928f9656))
* **capacity:** apply the ten-item limit to urgent work ([#428](https://github.com/intigraph/shantytown/issues/428)) ([38120f2](https://github.com/intigraph/shantytown/commit/38120f2dc27f7d949546ff9e48a5baae99dc00c6))
* **ci:** refuse tracker IDs in pull request titles ([#433](https://github.com/intigraph/shantytown/issues/433)) ([09c1c6a](https://github.com/intigraph/shantytown/commit/09c1c6a70d298dbe8cf254777e9063040e489211))
* **cycle:** explain agent-owned background task holds ([#402](https://github.com/intigraph/shantytown/issues/402)) ([f0e082d](https://github.com/intigraph/shantytown/commit/f0e082d8d1bf9f6fb9601cff9c17dd6b3891f1e5))
* **delivery:** page when an idle composer holds unmatched text while mail waits ([#439](https://github.com/intigraph/shantytown/issues/439)) ([a105d36](https://github.com/intigraph/shantytown/commit/a105d36895c07b0b9155e050fcf6cb2b4e96b05a))
* **delivery:** page when an idle composer holds unmatched text while mail waits ([a105d36](https://github.com/intigraph/shantytown/commit/a105d36895c07b0b9155e050fcf6cb2b4e96b05a))
* **dispatch:** admit task-authorized Claude authors ([#425](https://github.com/intigraph/shantytown/issues/425)) ([7420239](https://github.com/intigraph/shantytown/commit/7420239f03924fa166531e3cc5a8ca1232345041))
* **dispatch:** align work-class admission with Codex policy ([#392](https://github.com/intigraph/shantytown/issues/392)) ([f508f72](https://github.com/intigraph/shantytown/commit/f508f72f2d98cd3ffdba7b6b6c6f8da0d17aa6bf))
* **dispatch:** refill idle crew through normal admission ([#434](https://github.com/intigraph/shantytown/issues/434)) ([55bf9de](https://github.com/intigraph/shantytown/commit/55bf9deeaf8e7f99ba2c75fbb97abb8f95324a60))
* **dispatch:** restore Claude and Codex authoring with Codex reviews ([#429](https://github.com/intigraph/shantytown/issues/429)) ([4e6500e](https://github.com/intigraph/shantytown/commit/4e6500e808c49422987311f221d00cc54339f9e8))
* **ephemeral:** deliver the job prompt in checked steps; crash-to-shell is launch failed; spawns never rewrite shared role settings ([c1f97f3](https://github.com/intigraph/shantytown/commit/c1f97f364a6059df8c79dcdb9c0736bd1ee92afb))
* **ephemeral:** guarded actions need a verified identity; unattended launches gated ([#415](https://github.com/intigraph/shantytown/issues/415)) ([45c4dbe](https://github.com/intigraph/shantytown/commit/45c4dbeb5dbd88e639ebbf5e454c9864580e6fe3))
* **ephemeral:** guarded actions verify identity (strict opt-in); unattended launches gated ([45c4dbe](https://github.com/intigraph/shantytown/commit/45c4dbeb5dbd88e639ebbf5e454c9864580e6fe3))
* **ephemeral:** teardown removes worktrees the job created ([#413](https://github.com/intigraph/shantytown/issues/413)) ([c704c25](https://github.com/intigraph/shantytown/commit/c704c251a44d663ade09322757fc35c0e982838d))
* **ephemeral:** teardown removes worktrees the job created itself; keeps real work ([c704c25](https://github.com/intigraph/shantytown/commit/c704c251a44d663ade09322757fc35c0e982838d))
* **governor:** admit launches on any host when peers are down ([#396](https://github.com/intigraph/shantytown/issues/396)) ([7e6ea1b](https://github.com/intigraph/shantytown/commit/7e6ea1b06ab401f05c3cc6360d8455f1319e6d02))
* **governor:** never mistake a busy admission owner for an unreachable one ([#398](https://github.com/intigraph/shantytown/issues/398)) ([b56f091](https://github.com/intigraph/shantytown/commit/b56f0910d07545d88286bf7fdcd75411ccec9501))
* **governor:** publish advice knownness for blind lanes ([0ed9218](https://github.com/intigraph/shantytown/commit/0ed92183c61e3dfad8f94e8b3da5abbc8dd82c4a))
* **governor:** publish knownness=0 for blind lanes so dashboards see them ([#418](https://github.com/intigraph/shantytown/issues/418)) ([0ed9218](https://github.com/intigraph/shantytown/commit/0ed92183c61e3dfad8f94e8b3da5abbc8dd82c4a))
* **governor:** stale or invalid peer census is advisory, one-line notice ([#404](https://github.com/intigraph/shantytown/issues/404)) ([e2381de](https://github.com/intigraph/shantytown/commit/e2381dedc72d1cd7bac662eaeff51f086c4b4d34))
* **governor:** symmetric ±60s clock-skew tolerance for peer census ([#412](https://github.com/intigraph/shantytown/issues/412)) ([28ce620](https://github.com/intigraph/shantytown/commit/28ce62002190a6c3d95bd1e3ff4ca79d59db7500))
* **governor:** treat a usage window the plan does not offer as not applicable ([#437](https://github.com/intigraph/shantytown/issues/437)) ([f3b7381](https://github.com/intigraph/shantytown/commit/f3b73815d1f49778515d3d819deed8eaf49d65c3))
* harden ASK dispatch and undated inbox ordering ([#403](https://github.com/intigraph/shantytown/issues/403)) ([d62a096](https://github.com/intigraph/shantytown/commit/d62a0966c6f873adcf79702c44bc6a4d0ea24901))
* **haul:** keep human decisions off worker hooks ([#400](https://github.com/intigraph/shantytown/issues/400)) ([d277a53](https://github.com/intigraph/shantytown/commit/d277a53e97a395f9572917917d354932a85b6c06))
* **inbox:** bound metadata reads and count membership separately ([#401](https://github.com/intigraph/shantytown/issues/401)) ([942e491](https://github.com/intigraph/shantytown/commit/942e4913e180c0be1ec95b624174b8aa2f08e076))
* **item:** read back a comment whose write timed out before calling it unproven ([#395](https://github.com/intigraph/shantytown/issues/395)) ([2c739a7](https://github.com/intigraph/shantytown/commit/2c739a7a553b46ba6c0a429ed08a4fa09d34d6a0))
* **item:** say when a comment write landed nothing, and print every cause ([#360](https://github.com/intigraph/shantytown/issues/360)) ([4c3d91b](https://github.com/intigraph/shantytown/commit/4c3d91b9941153c079c461f08590917c542b22e2))
* **jobs:** decode verbose typed Quipu literal cells ([45e47aa](https://github.com/intigraph/shantytown/commit/45e47aafed3d33c61fa0a91cd887b009d6046e63))
* **jobs:** decode verbose typed Quipu literal cells in the job catalogue reader ([#416](https://github.com/intigraph/shantytown/issues/416)) ([45e47aa](https://github.com/intigraph/shantytown/commit/45e47aafed3d33c61fa0a91cd887b009d6046e63))
* keep human decisions out of dispatch and sort undated inboxes last ([d62a096](https://github.com/intigraph/shantytown/commit/d62a0966c6f873adcf79702c44bc6a4d0ea24901))
* **preflight:** preserve untracked private scratch directories ([#431](https://github.com/intigraph/shantytown/issues/431)) ([e725325](https://github.com/intigraph/shantytown/commit/e7253254d60d99d5d89ef57a8dce12fd1bf3c7b7))
* **provenance:** retain native hook session in lifecycle writes ([#427](https://github.com/intigraph/shantytown/issues/427)) ([a5275a8](https://github.com/intigraph/shantytown/commit/a5275a8eeab21da36a30ac2e292c119890dc7878))
* **ranking:** read the digest's cohorts with a bounded indexed reader ([#440](https://github.com/intigraph/shantytown/issues/440)) ([67e9436](https://github.com/intigraph/shantytown/commit/67e9436aefe6e0700ddaa81e20cf7dd09f529255))
* **ranking:** read the digest's cohorts with a bounded indexed reader ([67e9436](https://github.com/intigraph/shantytown/commit/67e9436aefe6e0700ddaa81e20cf7dd09f529255))
* **share:** admit tracked agent-file aliases and export the policy catalogue ([#436](https://github.com/intigraph/shantytown/issues/436)) ([352f83b](https://github.com/intigraph/shantytown/commit/352f83bbe48ce2339b8f5deb7f84264223a70835))
* **shares:** carry the reviewed empty alignment member ([#394](https://github.com/intigraph/shantytown/issues/394)) ([0ae8dbf](https://github.com/intigraph/shantytown/commit/0ae8dbf20d923cc92d9d3a2f681ffc9ee15ce2b8))
* **spawn:** an ephemeral job is delivered when its turn starts ([#411](https://github.com/intigraph/shantytown/issues/411)) ([c1f97f3](https://github.com/intigraph/shantytown/commit/c1f97f364a6059df8c79dcdb9c0736bd1ee92afb))
* **stop-policy:** rank 2a ignores host-bound and live-ephemeral items ([#407](https://github.com/intigraph/shantytown/issues/407)) ([07a5057](https://github.com/intigraph/shantytown/commit/07a50570a8f12a5c10e4a92d863e3b51f02a6d3a))
* **tend:** busy agent's queued sends are pending, not delivery-stalled ([#410](https://github.com/intigraph/shantytown/issues/410)) ([1de7c92](https://github.com/intigraph/shantytown/commit/1de7c922b2b39bcebb4815b45d288761db7a3a89))
* **tmux:** observe Darwin launch posture with native process probes ([36451f8](https://github.com/intigraph/shantytown/commit/36451f89735912fa9ecd78cf06242df355da513d))
* **tmux:** read macOS launch posture without GNU ps options ([#420](https://github.com/intigraph/shantytown/issues/420)) ([36451f8](https://github.com/intigraph/shantytown/commit/36451f89735912fa9ecd78cf06242df355da513d))
* **tmux:** start the fleet tmux server in its own user scope when launched from a user service ([#417](https://github.com/intigraph/shantytown/issues/417)) ([b2e5d9f](https://github.com/intigraph/shantytown/commit/b2e5d9ff7a675b5b7941c6511d6627cd6f4ffe08))
* **work item:** keep may-still-land on a failed comment read-back; match author ([#399](https://github.com/intigraph/shantytown/issues/399)) ([a3ea4fd](https://github.com/intigraph/shantytown/commit/a3ea4fdabd4b75bad30e1851cbdd8bcbf1af68bf))


### Performance Improvements

* **seeds:** share watermark windows and support push projection reads ([#422](https://github.com/intigraph/shantytown/issues/422)) ([2300f4d](https://github.com/intigraph/shantytown/commit/2300f4d594b4c711f59433a8de2246a1cd6b1cf2))


### Documentation

* **design:** agy (Antigravity CLI) as a harness ([#442](https://github.com/intigraph/shantytown/issues/442)) ([ff3980e](https://github.com/intigraph/shantytown/commit/ff3980e2f6efd66bc058edc9be59dae64454d752))
* **design:** messages in their own windowed graph and lifecycle ([#430](https://github.com/intigraph/shantytown/issues/430)) ([861ca94](https://github.com/intigraph/shantytown/commit/861ca945ff1569cfad7c398fa9a80c08ae09c661))


### Tests

* **staleness:** keep origin/main frozen under git 2.56 push-to-URL ([#397](https://github.com/intigraph/shantytown/issues/397)) ([3191e2a](https://github.com/intigraph/shantytown/commit/3191e2a6afd3e373e859f97ef34320efbf2d4ba3))

## [0.8.0](https://github.com/intigraph/shantytown/compare/v0.7.1...v0.8.0) (2026-10-25)


### Features

* add verified installer and concise stack guide ([#339](https://github.com/intigraph/shantytown/issues/339)) ([df008dd](https://github.com/intigraph/shantytown/commit/df008dd7d11e467ae864171bc1f344599294c868))
* **anchor:** point each session at the deployment's process-rules query ([#342](https://github.com/intigraph/shantytown/issues/342)) ([a62f35d](https://github.com/intigraph/shantytown/commit/a62f35da4b8cadc4f2754de526e035d4ddc11abc))
* **auth:** materialize crew credentials in private runtime files ([#311](https://github.com/intigraph/shantytown/issues/311)) ([1277d0a](https://github.com/intigraph/shantytown/commit/1277d0a4b9ad92c53e0abc12b769eb0694e3238c))
* bind agent actors to enrolled keys and isolated Unix users ([#333](https://github.com/intigraph/shantytown/issues/333)) ([b61e537](https://github.com/intigraph/shantytown/commit/b61e53723f1e75e5c6484f8eca79d9e8d2ffdb5f))
* bound routine administrator Stop wakes with an opt-in policy ([#305](https://github.com/intigraph/shantytown/issues/305)) ([ce995db](https://github.com/intigraph/shantytown/commit/ce995db60403bb1ccfd084a15cf2133f69b04ebc))
* capture ceiling-transfer advisory evidence at the fleet sweep ([9a77bbe](https://github.com/intigraph/shantytown/commit/9a77bbed51097ef7dc58bf96c977e064593d84d0))
* capture ceiling-transfer inputs and outcomes for independent policy assessment ([#315](https://github.com/intigraph/shantytown/issues/315)) ([9a77bbe](https://github.com/intigraph/shantytown/commit/9a77bbed51097ef7dc58bf96c977e064593d84d0))
* **context:** judge exceptions above percentage handoff target ([#363](https://github.com/intigraph/shantytown/issues/363)) ([ff0781a](https://github.com/intigraph/shantytown/commit/ff0781acc6ba81655a3ff0b4db142693969775eb))
* **cost:** bind sampler review transitions to exact windows ([#373](https://github.com/intigraph/shantytown/issues/373)) ([5cca3a9](https://github.com/intigraph/shantytown/commit/5cca3a98322789cd2297fa2d3bbc2b122efc8ebc))
* **cost:** project request usage by UTC day for frozen joins ([#299](https://github.com/intigraph/shantytown/issues/299)) ([0c0820f](https://github.com/intigraph/shantytown/commit/0c0820fbc89885239c8662b6c1c4041eb32f14c5))
* **crew:** add bounded local review-routing observations ([#357](https://github.com/intigraph/shantytown/issues/357)) ([dbabbe8](https://github.com/intigraph/shantytown/commit/dbabbe84ed8f2c3c047d5aeb5ab2d16b3b2fc1b2))
* declare finite command sources before tracker preflight ([#302](https://github.com/intigraph/shantytown/issues/302)) ([bb9f8d2](https://github.com/intigraph/shantytown/commit/bb9f8d2a4503c0b4b9c1721185f52316e5ccfc6a))
* **deferrals:** evaluate registered natural-event evidence ([83c8ab1](https://github.com/intigraph/shantytown/commit/83c8ab151925d81a670463da60982b3f76187f64))
* **deferrals:** report a prose gate that is met while the field waits on a date ([#260](https://github.com/intigraph/shantytown/issues/260)) ([66284bd](https://github.com/intigraph/shantytown/commit/66284bdd8000c785d35a5bb4cc35cd26803bf62c))
* **deferrals:** support registered natural-event resume conditions ([#295](https://github.com/intigraph/shantytown/issues/295)) ([83c8ab1](https://github.com/intigraph/shantytown/commit/83c8ab151925d81a670463da60982b3f76187f64))
* **defer:** resume on a published release or an installed version ([#344](https://github.com/intigraph/shantytown/issues/344)) ([548ad03](https://github.com/intigraph/shantytown/commit/548ad0371f7ef1790fef0a933f5276294e4ae876))
* discover and pair existing Codex agents ([#320](https://github.com/intigraph/shantytown/issues/320)) ([708b034](https://github.com/intigraph/shantytown/commit/708b0348d7ff5dbe140397b95f0b339a4c23a2b4))
* **dispatch:** route authoring by authoritative work class ([#349](https://github.com/intigraph/shantytown/issues/349)) ([0f73ae6](https://github.com/intigraph/shantytown/commit/0f73ae6a66bf447741f56b54580b915cc4d43131))
* escalate work held by stopped agents ([#330](https://github.com/intigraph/shantytown/issues/330)) ([64d71e2](https://github.com/intigraph/shantytown/commit/64d71e23e85cc3b6df540ead3adaac0948b8a24f))
* honor deployment defaults for identity registries ([#275](https://github.com/intigraph/shantytown/issues/275)) ([b102211](https://github.com/intigraph/shantytown/commit/b10221158866a576270949b78ada63743b7a81fb))
* **identity:** observe per-agent signing profiles for Seeds writes ([#390](https://github.com/intigraph/shantytown/issues/390)) ([1b32b5e](https://github.com/intigraph/shantytown/commit/1b32b5ef706b282b6a83fdbe5f1f40d57fe1ac7c))
* **inbox:** batch explicit routine administrator progress ([#326](https://github.com/intigraph/shantytown/issues/326)) ([8fdc5f1](https://github.com/intigraph/shantytown/commit/8fdc5f1e22d1472f32489062d84c25da07d6f346))
* **jobs:** create a keyed seed before scheduled agent assignment ([#324](https://github.com/intigraph/shantytown/issues/324)) ([ca672b4](https://github.com/intigraph/shantytown/commit/ca672b4c8efff2f2e1471fe5728274cfdfd4fd89))
* **jobs:** decode weekly wall-clock catalogue declarations ([#341](https://github.com/intigraph/shantytown/issues/341)) ([f7974a5](https://github.com/intigraph/shantytown/commit/f7974a5555493e423487964b6b074548f44f95ba))
* **jobs:** expose validated declarations as versioned JSON ([#272](https://github.com/intigraph/shantytown/issues/272)) ([592f5e2](https://github.com/intigraph/shantytown/commit/592f5e236dce12d97457ea80f7260e16a64b601e))
* **jobs:** report durable inbox outcomes to signed schedule executor ([#323](https://github.com/intigraph/shantytown/issues/323)) ([10bd08b](https://github.com/intigraph/shantytown/commit/10bd08b97fd758ad1f597946b23df571b2e1982d))
* **memory:** add bounded crew file sync and Claude lifecycle ([#347](https://github.com/intigraph/shantytown/issues/347)) ([f7cc909](https://github.com/intigraph/shantytown/commit/f7cc9097e0b1eff244dc4d9afef7863de93db47a))
* project governed role responsibilities and ranking advice ([#388](https://github.com/intigraph/shantytown/issues/388)) ([a1984a3](https://github.com/intigraph/shantytown/commit/a1984a336056252b2766262493ff703e03a7d318))
* publish versioned stopped-owner observations (aegis-xgt) ([#384](https://github.com/intigraph/shantytown/issues/384)) ([cd2e749](https://github.com/intigraph/shantytown/commit/cd2e749fd723959e40049e00c32692cd042ded33))
* **rank:** use work ranks in anchor and fleet ordering ([#314](https://github.com/intigraph/shantytown/issues/314)) ([878f24e](https://github.com/intigraph/shantytown/commit/878f24ea0743f8e0a49e2f9f4fb98aa150a59aa0))
* run private Seeds commands after native admission ([#316](https://github.com/intigraph/shantytown/issues/316)) ([c666ed2](https://github.com/intigraph/shantytown/commit/c666ed268a277d57b0db63cf12b789d42cbe984d))
* share scheduled overdue and unlock reminder digests ([#255](https://github.com/intigraph/shantytown/issues/255)) ([bd203ca](https://github.com/intigraph/shantytown/commit/bd203ca0b3b9368c59a948f9713c7736a39b105d))
* ship repository-owned pointer pendant source ([#338](https://github.com/intigraph/shantytown/issues/338)) ([a928cb3](https://github.com/intigraph/shantytown/commit/a928cb32b03784b70cddf51200b82b0c54e7bf22))
* **skills:** adopt six crew-workflow skills from skein ([#257](https://github.com/intigraph/shantytown/issues/257)) ([29248b5](https://github.com/intigraph/shantytown/commit/29248b5d38c1d051efbed7790df137d9a251db37))
* surface versioned scope changes and owner acknowledgement ([#262](https://github.com/intigraph/shantytown/issues/262)) ([15ddda5](https://github.com/intigraph/shantytown/commit/15ddda519e481f70277ce94c0dad826c907d17b4))
* **tend:** name the slowest sweeps when the pass sheds its budget (aegis-qc2) ([#292](https://github.com/intigraph/shantytown/issues/292)) ([440e4bc](https://github.com/intigraph/shantytown/commit/440e4bca9a84b8b9b11bcfc7884f2cb96094a4cc))
* **workspace:** support mounted storage for new worktrees ([#343](https://github.com/intigraph/shantytown/issues/343)) ([d2842bc](https://github.com/intigraph/shantytown/commit/d2842bcb7d4abb2211531325dbd6dde20c7d2289))


### Bug Fixes

* align dispatch guidance with current crew process ([#334](https://github.com/intigraph/shantytown/issues/334)) ([f0f15c8](https://github.com/intigraph/shantytown/commit/f0f15c8b3f9d557b5218445c88e5e42b65553891))
* avoid repeating failed exact item reads ([#285](https://github.com/intigraph/shantytown/issues/285)) ([baf725b](https://github.com/intigraph/shantytown/commit/baf725b94621565658c6acf9e8fabd9283068079))
* bound known-item display queries by exact subjects ([#327](https://github.com/intigraph/shantytown/issues/327)) ([b431498](https://github.com/intigraph/shantytown/commit/b431498a5663c0fe75761eeb809aff107809d55b))
* **capacity:** count real work and bound automatic assignment ([#332](https://github.com/intigraph/shantytown/issues/332)) ([82c0f03](https://github.com/intigraph/shantytown/commit/82c0f0394b06acbb2e3738a6bb7ec5bb7f1160cf))
* **capacity:** refresh admission counts and record P0 overflow ([#351](https://github.com/intigraph/shantytown/issues/351)) ([71522ae](https://github.com/intigraph/shantytown/commit/71522aeca34f9443b72c9bd5c5ac0254a7a3a881))
* **codex:** queue owned busy-pane input with Tab first ([#358](https://github.com/intigraph/shantytown/issues/358)) ([a1af237](https://github.com/intigraph/shantytown/commit/a1af23766217ba10da93eba5c1c1a880a4ed4680))
* **codex:** revert busy-input change that strands wrapped messages ([#366](https://github.com/intigraph/shantytown/issues/366)) ([8ae1e18](https://github.com/intigraph/shantytown/commit/8ae1e18f30084de07fff4f0aac3b276af086800b))
* **cycle:** check automatic pane state before costly preflight ([#294](https://github.com/intigraph/shantytown/issues/294)) ([04b0b75](https://github.com/intigraph/shantytown/commit/04b0b75916e5f98eefa6d0aa6ec1f854cee3b08a))
* **cycle:** make concurrent refusal receipts safe ([#382](https://github.com/intigraph/shantytown/issues/382)) ([9f299b6](https://github.com/intigraph/shantytown/commit/9f299b6b0b9436db08c486670dba78a48e07b73a))
* **cycle:** verify landed work and retain explicit request overrides ([#389](https://github.com/intigraph/shantytown/issues/389)) ([6a7dca7](https://github.com/intigraph/shantytown/commit/6a7dca712cc5ed2633932b310d8957d45898a996))
* **deferrals:** split explicit structural-cost refusals (aegis-tdf) ([0dd0344](https://github.com/intigraph/shantytown/commit/0dd0344e5136ead011712ce3fa799986cf7b083c))
* **deferrals:** split structural-cost refusals within the batch budget ([#371](https://github.com/intigraph/shantytown/issues/371)) ([0dd0344](https://github.com/intigraph/shantytown/commit/0dd0344e5136ead011712ce3fa799986cf7b083c))
* deliver the admin wake hook through scoped provisioning ([#309](https://github.com/intigraph/shantytown/issues/309)) ([2811002](https://github.com/intigraph/shantytown/commit/281100288e7a196afcf88e37ab342880ed02afea))
* **delivery:** stale hold notices no longer strand Codex composers; page on a stranded composer ([#386](https://github.com/intigraph/shantytown/issues/386)) ([7ffe322](https://github.com/intigraph/shantytown/commit/7ffe322547bd63b5c342cb019bb5bad59e0736d7))
* **dispatch:** honor configured keeper class exemptions ([#364](https://github.com/intigraph/shantytown/issues/364)) ([a102c44](https://github.com/intigraph/shantytown/commit/a102c448ec274d6ce50cae616181b053a7393f61))
* exclude human decision records from work capacity ([#385](https://github.com/intigraph/shantytown/issues/385)) ([418a940](https://github.com/intigraph/shantytown/commit/418a9408317add928b8674264e24d9b95a131219))
* exempt administrator launches from routine governor admission ([#319](https://github.com/intigraph/shantytown/issues/319)) ([51ea205](https://github.com/intigraph/shantytown/commit/51ea2057aa06e29757732a4361a1d4f3b9fa635b))
* **governor:** reserve administrator capacity inside account caps ([#278](https://github.com/intigraph/shantytown/issues/278)) ([7f8fded](https://github.com/intigraph/shantytown/commit/7f8fded808abf8b05aa5c6a685572886bafc0a80))
* **haul:** scope active anchor reads to their owner ([#298](https://github.com/intigraph/shantytown/issues/298)) ([03451cd](https://github.com/intigraph/shantytown/commit/03451cd227e374d9f33a63000333cbaaad36b043))
* hold current safeguard refusals and notify the administrator ([#370](https://github.com/intigraph/shantytown/issues/370)) ([311d78d](https://github.com/intigraph/shantytown/commit/311d78d034523a3f1e21c9f38c6509987a57a6d9))
* **hooks:** back off failed tracking reads while preserving UNKNOWN ([#287](https://github.com/intigraph/shantytown/issues/287)) ([aa4b3f5](https://github.com/intigraph/shantytown/commit/aa4b3f5662f1fc3483205fb95e3d20ab828c6f44))
* **inbox:** combine owner status proof with candidate read ([#328](https://github.com/intigraph/shantytown/issues/328)) ([1434b3d](https://github.com/intigraph/shantytown/commit/1434b3df1c80c92055ad8d6a470c15b62d81b54e))
* **inbox:** preserve durable receipts across concurrent sends ([#346](https://github.com/intigraph/shantytown/issues/346)) ([ef5edbd](https://github.com/intigraph/shantytown/commit/ef5edbd381dfcaeeca972bb1f3bfc6df5c00d49c))
* **inbox:** scope metadata joins to each recipient ([#365](https://github.com/intigraph/shantytown/issues/365)) ([cfbf216](https://github.com/intigraph/shantytown/commit/cfbf216ab929cfca82098f0987996b7e64215e40))
* **input:** classify and clear multiline Codex composers ([#367](https://github.com/intigraph/shantytown/issues/367)) ([9b7e042](https://github.com/intigraph/shantytown/commit/9b7e04244833286b1170272c495b5e9c6179f271))
* **input:** classify wrapped Codex composers without losing color state ([#354](https://github.com/intigraph/shantytown/issues/354)) ([d5dd212](https://github.com/intigraph/shantytown/commit/d5dd2125d43da9d6e0c96a2f427b5b247c40e8ee))
* **input:** recognize wrapped Codex composers and color attributes ([d5dd212](https://github.com/intigraph/shantytown/commit/d5dd2125d43da9d6e0c96a2f427b5b247c40e8ee))
* **jobs:** a detached exec runner must leave the tend unit's cgroup ([#271](https://github.com/intigraph/shantytown/issues/271)) ([48c2bc4](https://github.com/intigraph/shantytown/commit/48c2bc4f6fc1e1ab7e7067c93bbbc9723974d96c))
* **jobs:** surface store admission and terminal failures ([#325](https://github.com/intigraph/shantytown/issues/325)) ([90ff879](https://github.com/intigraph/shantytown/commit/90ff87992594efa46f58d54bb405c2f979749e22))
* **memory:** restore bounded sync with process-exit race repair ([#383](https://github.com/intigraph/shantytown/issues/383)) ([2893e4c](https://github.com/intigraph/shantytown/commit/2893e4cb41630435d45e855ece288372f8f8ba13))
* **overdue:** retain safe read failure diagnostics ([#281](https://github.com/intigraph/shantytown/issues/281)) ([2873839](https://github.com/intigraph/shantytown/commit/2873839be02c5b28570e144bc4172764554ae6f2))
* preserve launchd routing and peer SSH diagnostics ([#296](https://github.com/intigraph/shantytown/issues/296)) ([f3d23bf](https://github.com/intigraph/shantytown/commit/f3d23bfdb2344d491f3fafb8da19f5e26ba922b6))
* preserve launchd tracker routing and SSH transport causes ([f3d23bf](https://github.com/intigraph/shantytown/commit/f3d23bfdb2344d491f3fafb8da19f5e26ba922b6))
* preserve observed dispatch submission ([#336](https://github.com/intigraph/shantytown/issues/336)) ([bf68691](https://github.com/intigraph/shantytown/commit/bf6869199bdeae416c88284c3e9106abd65a4402))
* **provision:** repair StopFailure in existing Claude settings ([#378](https://github.com/intigraph/shantytown/issues/378)) ([6f74ff3](https://github.com/intigraph/shantytown/commit/6f74ff338c1f29002d4218e748bafe2f4c23b683))
* **pr:** refuse renamed repository aliases before creation ([#307](https://github.com/intigraph/shantytown/issues/307)) ([ae3b001](https://github.com/intigraph/shantytown/commit/ae3b00165cd03f3fcc3b6d0519f94c108f4a4099))
* **pr:** verify mapped legacy origins through canonical redirects ([#368](https://github.com/intigraph/shantytown/issues/368)) ([7c1d5d6](https://github.com/intigraph/shantytown/commit/7c1d5d6434d01f04d67bc19fd2c2a85ffabed3e3))
* **push:** explain caller checkout guard for explicit sources ([#297](https://github.com/intigraph/shantytown/issues/297)) ([04293eb](https://github.com/intigraph/shantytown/commit/04293eb89ca15bb9eb526b32d1d768bd278bc451))
* **push:** find provisioned crew worktrees from container names ([#301](https://github.com/intigraph/shantytown/issues/301)) ([b85bc31](https://github.com/intigraph/shantytown/commit/b85bc310e74c825fbe415a1a7e48ccbaeb7bc844))
* **push:** give validation hooks a bounded 600-second default ([#313](https://github.com/intigraph/shantytown/issues/313)) ([2d4ab81](https://github.com/intigraph/shantytown/commit/2d4ab813a2266f6278c66bf0d9ee1a3fe71c62cc))
* **push:** name literal worktree path in bare-source refusal ([#303](https://github.com/intigraph/shantytown/issues/303)) ([eb2d3c8](https://github.com/intigraph/shantytown/commit/eb2d3c8ee90d41cc9e9001f8ca9ee7246d0f7e48))
* **push:** never push a declared mirror; mirrors never prove publication ([#269](https://github.com/intigraph/shantytown/issues/269)) ([819cde2](https://github.com/intigraph/shantytown/commit/819cde2f2246aa2ae962993a75e11e8b225f9565))
* **push:** refuse write-frozen remote hosts before publication ([#291](https://github.com/intigraph/shantytown/issues/291)) ([69c1d0e](https://github.com/intigraph/shantytown/commit/69c1d0ef0c817424dcc5d9b85c528dcf9e0a7109))
* **quiet-time:** deliver hold transitions and stale warnings ([#353](https://github.com/intigraph/shantytown/issues/353)) ([831a2f0](https://github.com/intigraph/shantytown/commit/831a2f0b9cda31c999c4e12d6809b184aaa2e3f4))
* **quipu:** derive provenance on shared HTTP transports ([#391](https://github.com/intigraph/shantytown/issues/391)) ([a995b9a](https://github.com/intigraph/shantytown/commit/a995b9aa1c106d1c88daadff9850b5617806eaf1))
* **reads:** attribute Quipu requests to the declared or local host ([85b6e5e](https://github.com/intigraph/shantytown/commit/85b6e5e34b521010cce64bf650644a6863e2ed06))
* **reads:** include host attribution on Quipu reads ([#290](https://github.com/intigraph/shantytown/issues/290)) ([85b6e5e](https://github.com/intigraph/shantytown/commit/85b6e5e34b521010cce64bf650644a6863e2ed06))
* recover workspace memory in Codex startup context ([#318](https://github.com/intigraph/shantytown/issues/318)) ([bf6a333](https://github.com/intigraph/shantytown/commit/bf6a333c2de1451e1d9fc18e84072645dca558ae))
* refuse ASK classification on deferred work ([#377](https://github.com/intigraph/shantytown/issues/377)) ([80f91ea](https://github.com/intigraph/shantytown/commit/80f91eaf19cc69c03836c7bb823786075e14e7ae))
* refuse unattended cycling with truncated shell footers ([#276](https://github.com/intigraph/shantytown/issues/276)) ([f8b788e](https://github.com/intigraph/shantytown/commit/f8b788eb5c0e2df182285c0f6a8e001004f82b66))
* restore split deferred candidate reads ([#362](https://github.com/intigraph/shantytown/issues/362)) ([56df76b](https://github.com/intigraph/shantytown/commit/56df76b86e3730e781b3d89a53ce2232e0624e31))
* resume satisfied machine-bound deferrals ([#369](https://github.com/intigraph/shantytown/issues/369)) ([516f3b2](https://github.com/intigraph/shantytown/commit/516f3b242d0df7b9d0efffad56691f695b4fdc52))
* retain and recover unsubmitted Codex notices ([5efa6e3](https://github.com/intigraph/shantytown/commit/5efa6e36bb97a2cefc3e2e56994d640c1168c805))
* retain scheduled reminder receipt after delivery ([#277](https://github.com/intigraph/shantytown/issues/277)) ([6f57356](https://github.com/intigraph/shantytown/commit/6f573562c55ff62841cb5878d8822a37825a9069))
* retain unconfirmed Codex notices and escalate stalled delivery ([21d13b5](https://github.com/intigraph/shantytown/commit/21d13b51911f4312c6f1cf08400e75d885134311))
* retire bundle-owned Codex notify on unregister ([#266](https://github.com/intigraph/shantytown/issues/266)) ([85fde58](https://github.com/intigraph/shantytown/commit/85fde581526af6092c423b5ec2a907891283c2e4))
* revert memory sync after confirmed main failure ([#381](https://github.com/intigraph/shantytown/issues/381)) ([71cd447](https://github.com/intigraph/shantytown/commit/71cd44705c1d41cb5ef7a10cc588143da4a0b4b0))
* **review-routing:** keep bounded reads off watermark cache ([#380](https://github.com/intigraph/shantytown/issues/380)) ([154577d](https://github.com/intigraph/shantytown/commit/154577de1972711e04c3a6476d9af84bbdc230ff))
* **roles:** check parent stop eligibility against routing traits ([2322864](https://github.com/intigraph/shantytown/commit/232286406178df6478fbb803cbf2dff3e06afc07))
* **roles:** reject parents that cannot receive stop events ([#288](https://github.com/intigraph/shantytown/issues/288)) ([2322864](https://github.com/intigraph/shantytown/commit/232286406178df6478fbb803cbf2dff3e06afc07))
* route overdue notices for non-crew owners to administrator ([#273](https://github.com/intigraph/shantytown/issues/273)) ([c90765e](https://github.com/intigraph/shantytown/commit/c90765e89ea116f5b2aab234e3794031412ba107))
* seed empty prepared daemon package destinations ([#312](https://github.com/intigraph/shantytown/issues/312)) ([f8581d8](https://github.com/intigraph/shantytown/commit/f8581d889769a18cb45f99981c6cb26fb6a852b0))
* **seeds:** split deferral candidate reads within one budget ([#306](https://github.com/intigraph/shantytown/issues/306)) ([d510b68](https://github.com/intigraph/shantytown/commit/d510b6815cedd1a5641b894cf492134431447fc9))
* stop retrying busy transfer receivers within a pass ([#263](https://github.com/intigraph/shantytown/issues/263)) ([f243b76](https://github.com/intigraph/shantytown/commit/f243b76924211f630d44308d2878f325e25df7da))
* **stop:** exclude short deferred plates from spare capacity ([#280](https://github.com/intigraph/shantytown/issues/280)) ([99ffbec](https://github.com/intigraph/shantytown/commit/99ffbec7e503ca85c12b23bffea3c904d9db2329))
* **stop:** retain capacity for bounded external event gates ([#308](https://github.com/intigraph/shantytown/issues/308)) ([f057406](https://github.com/intigraph/shantytown/commit/f057406faf225701fdeb61a3de920a8d733a7757))
* **stop:** retain reports until the drain response is ready ([#317](https://github.com/intigraph/shantytown/issues/317)) ([2c88041](https://github.com/intigraph/shantytown/commit/2c880419efcdd25b91dcf49c0aa6c539c8ad631d))
* **tend:** back off refused cycle requests and read typed due dates in deferral candidates (aegis-qc2) ([#293](https://github.com/intigraph/shantytown/issues/293)) ([be8eba5](https://github.com/intigraph/shantytown/commit/be8eba5a4c8b9a0509b2b9169165e5711efcd6fb))
* **tend:** nudge live owners for short self-set deferrals ([#379](https://github.com/intigraph/shantytown/issues/379)) ([4cc84b1](https://github.com/intigraph/shantytown/commit/4cc84b1e0787e435834685d6ed82fcfe9d774ce9))
* **tmux:** journal sends refused by an occupied composer ([#345](https://github.com/intigraph/shantytown/issues/345)) ([1bed619](https://github.com/intigraph/shantytown/commit/1bed6198b52a6e4495411826e292729b251aceb6))
* **tmux:** never type into a pane in copy-mode; refuse and say so (aegis-6jx) ([#286](https://github.com/intigraph/shantytown/issues/286)) ([60987f6](https://github.com/intigraph/shantytown/commit/60987f6a2c9f24b930212846a48204491dab3061))
* **work:** refuse deferring ASK-class items ([#359](https://github.com/intigraph/shantytown/issues/359)) ([22ff05d](https://github.com/intigraph/shantytown/commit/22ff05d77a00fc4fbb6a011936876f091a7acdb4))
* **worktree:** collect remotely retained squash landings ([#289](https://github.com/intigraph/shantytown/issues/289)) ([22c563e](https://github.com/intigraph/shantytown/commit/22c563e64d2026389df15c043f4f55943bca91af))


### Performance Improvements

* combine owner plate status selection branches ([#284](https://github.com/intigraph/shantytown/issues/284)) ([6b0083f](https://github.com/intigraph/shantytown/commit/6b0083f69f505421bc8434056735a82265ddb962))
* **crew:** reuse roster observation for capacity counts ([#259](https://github.com/intigraph/shantytown/issues/259)) ([31e6773](https://github.com/intigraph/shantytown/commit/31e677317458f02380e11a8aa1c5d7005c9e634a))
* **inbox:** read message prefixes in one native projection ([#283](https://github.com/intigraph/shantytown/issues/283)) ([f00120e](https://github.com/intigraph/shantytown/commit/f00120e463995b9582567503107e0db6b2f8960e))
* **inbox:** read receipt metadata in one fresh observation ([#361](https://github.com/intigraph/shantytown/issues/361)) ([5d5d967](https://github.com/intigraph/shantytown/commit/5d5d967e07f933672adb72ffdb228e2f43e44cc8))
* **inbox:** select named receipts without queue enumeration ([#337](https://github.com/intigraph/shantytown/issues/337)) ([81e316f](https://github.com/intigraph/shantytown/commit/81e316f2780292a4490f47ede773b06c8033601a))
* **readiness:** avoid correlated blocker queries ([#375](https://github.com/intigraph/shantytown/issues/375)) ([46ce5c4](https://github.com/intigraph/shantytown/commit/46ce5c4d2540503de94f097a3d0042db33a1a1eb))
* **seeds:** share owner guard and candidate requests ([#335](https://github.com/intigraph/shantytown/issues/335)) ([d8902bc](https://github.com/intigraph/shantytown/commit/d8902bcdf3b6c5e83de01603bc84cc25873b5462))
* **seeds:** share owner validation with candidate reads ([d8902bc](https://github.com/intigraph/shantytown/commit/d8902bcdf3b6c5e83de01603bc84cc25873b5462))
* **seeds:** share transaction-bound projection reads ([#355](https://github.com/intigraph/shantytown/issues/355)) ([27c4a57](https://github.com/intigraph/shantytown/commit/27c4a57992a0db86913eda16b837237c9b7c6681))
* select deferred candidates before Action joins ([#261](https://github.com/intigraph/shantytown/issues/261)) ([c43f4c0](https://github.com/intigraph/shantytown/commit/c43f4c0dce042a011012ef26cbacf3b21a2bbe6d))


### Documentation

* add Rikuy to the shared stack table ([#329](https://github.com/intigraph/shantytown/issues/329)) ([d971d14](https://github.com/intigraph/shantytown/commit/d971d14b67aa57e4bd1826c01b1fa910a37bc571))
* clarify Bobbin and Yupana stack descriptions ([#350](https://github.com/intigraph/shantytown/issues/350)) ([1889380](https://github.com/intigraph/shantytown/commit/188938041424e9dff3a233580e7742ad1de2bf7a))
* introduce the software factory and everyday operations crew ([#267](https://github.com/intigraph/shantytown/issues/267)) ([ff7bdc5](https://github.com/intigraph/shantytown/commit/ff7bdc59d550dbaa4de25d4e86b82066780bff30))
* make pipx PATH and single-user preview explicit ([#300](https://github.com/intigraph/shantytown/issues/300)) ([8f1d426](https://github.com/intigraph/shantytown/commit/8f1d426bf91dd392937d00620739ff24069d634f))
* preview everyday routines with one agent ([#304](https://github.com/intigraph/shantytown/issues/304)) ([4b48bce](https://github.com/intigraph/shantytown/commit/4b48bce25e8926ae307f29beab2fa5ccfcb9a5cc))
* record Codex notice custody before and after ([550d4f5](https://github.com/intigraph/shantytown/commit/550d4f59829f5896d9fe1ea3fae3cc67d040bc05))
* **remote:** add scoped phone onboarding and recovery runbook ([#322](https://github.com/intigraph/shantytown/issues/322)) ([2ba4862](https://github.com/intigraph/shantytown/commit/2ba4862f313ae153d4baf6851d09bd8422d34c57))
* skein is archived; stop describing it as a live integration ([#270](https://github.com/intigraph/shantytown/issues/270)) ([42c4908](https://github.com/intigraph/shantytown/commit/42c4908360cd5455b29e8c79518a0e950ce7935a))
* synchronize the canonical stack overview ([#352](https://github.com/intigraph/shantytown/issues/352)) ([37e714e](https://github.com/intigraph/shantytown/commit/37e714e6b83a3a6394262f5d8074ae298099d458))
* synchronize the canonical stack overview ([#372](https://github.com/intigraph/shantytown/issues/372)) ([3f1a92c](https://github.com/intigraph/shantytown/commit/3f1a92cf895bc6f7557ac7efbb49ee7d35e8ba1a))


### Tests

* accept explicit delivery roots in pane fixtures ([803c332](https://github.com/intigraph/shantytown/commit/803c332bdc16f83dc894d4f53871ee02bc38d469))


### Maintenance

* relicense under Apache-2.0 ([#348](https://github.com/intigraph/shantytown/issues/348)) ([b485f80](https://github.com/intigraph/shantytown/commit/b485f80a22786466f40885cc1cc7215256933c38))


### Continuous Integration

* enforce conventional squash titles and complete release notes ([#264](https://github.com/intigraph/shantytown/issues/264)) ([08d98d2](https://github.com/intigraph/shantytown/commit/08d98d28ad5adb5448b42ac648dbbe5bfbc41c7a))

## [0.7.1](https://github.com/scbrown/shantytown/compare/v0.7.0...v0.7.1) (2026-10-15)


### Bug Fixes

* **release:** skip the PyPI upload until the Trusted Publisher is registered ([#256](https://github.com/scbrown/shantytown/issues/256)) ([92aac68](https://github.com/scbrown/shantytown/commit/92aac682d71c3ed4235315edcff89b232b4c3d2a))


### Performance Improvements

* reuse successful owner shape reads within one crew render ([#254](https://github.com/scbrown/shantytown/issues/254)) ([585fcea](https://github.com/scbrown/shantytown/commit/585fceaf68a8118dacf3e5a2dcc46ed5b7ce28d3))

## [0.7.0](https://github.com/scbrown/shantytown/compare/v0.6.0...v0.7.0) (2026-10-14)


### Features

* **maintenance:** add reviewed-plan Codex release retention ([#227](https://github.com/scbrown/shantytown/issues/227)) ([72ad83c](https://github.com/scbrown/shantytown/commit/72ad83c9edc7bac7efea1c21f6bfdc14a572c625))
* publish checked releases to PyPI through GitHub OIDC ([#247](https://github.com/scbrown/shantytown/issues/247)) ([5bbb240](https://github.com/scbrown/shantytown/commit/5bbb240404c6a6e8383f9ee07fda691521103d4c))
* **tend:** move ceiling-held work to a claude agent with headroom ([#248](https://github.com/scbrown/shantytown/issues/248)) ([d3df479](https://github.com/scbrown/shantytown/commit/d3df47964df6a23ea7f4ee720f57e1dcce9856df))


### Bug Fixes

* contain scrub selftest setup failures ([#235](https://github.com/scbrown/shantytown/issues/235)) ([cff5bfa](https://github.com/scbrown/shantytown/commit/cff5bfa9ad9ceef341ff2140c15badaa864cd60f))
* **cycle:** name the blocker when a --self waiter times out ([#251](https://github.com/scbrown/shantytown/issues/251)) ([994f9f1](https://github.com/scbrown/shantytown/commit/994f9f102fbe5982709a27e143adfa9ea441600f))
* keep Git maintenance out of disposable selftests ([#243](https://github.com/scbrown/shantytown/issues/243)) ([780f56c](https://github.com/scbrown/shantytown/commit/780f56ca9131988fcfe00be3d1054d5168b609ae))
* **packages:** create the shared parent with private mode ([#241](https://github.com/scbrown/shantytown/issues/241)) ([c220066](https://github.com/scbrown/shantytown/commit/c2200662533bdc277f0be4b46def0787acadb637))
* **push:** honor verified explicit linked worktree source ([#240](https://github.com/scbrown/shantytown/issues/240)) ([d66c01f](https://github.com/scbrown/shantytown/commit/d66c01f129209d736acc164aac1745a153487359))
* **reads:** preserve tracker context and separate tend source ([#238](https://github.com/scbrown/shantytown/issues/238)) ([1cc3e0d](https://github.com/scbrown/shantytown/commit/1cc3e0d17c5f8aa59549956d585d09c50c591f03))
* **seeds:** filter malformed status candidates before owner joins ([#252](https://github.com/scbrown/shantytown/issues/252)) ([b982b08](https://github.com/scbrown/shantytown/commit/b982b08b04dbcfa7de2b9374d1b3af2ce79a682f))
* **work-item:** read date-only fields and name the field a row breaks ([#249](https://github.com/scbrown/shantytown/issues/249)) ([1dcc282](https://github.com/scbrown/shantytown/commit/1dcc282ab96aa7281d645e6ff6029a3ac1ade974))
* **work-item:** support explicit guarded text replacement ([#245](https://github.com/scbrown/shantytown/issues/245)) ([7674460](https://github.com/scbrown/shantytown/commit/7674460ead871661c4028ed477584eecca10f17f))


### Performance Improvements

* **seeds:** batch stop queue and roster reads ([#250](https://github.com/scbrown/shantytown/issues/250)) ([6db583e](https://github.com/scbrown/shantytown/commit/6db583e0cd0ad75c0e743d59c083c53ada1a87fe))
* **seeds:** index plain-status absence in crew validation ([#253](https://github.com/scbrown/shantytown/issues/253)) ([3b32748](https://github.com/scbrown/shantytown/commit/3b32748c044784db9bc6189304293691664cdbcc))

## [0.6.0](https://github.com/scbrown/shantytown/compare/v0.5.0...v0.6.0) (2026-10-13)


### Features

* **cycle:** check checkpoint quality before accepting handoffs ([#154](https://github.com/scbrown/shantytown/issues/154)) ([dab9dd2](https://github.com/scbrown/shantytown/commit/dab9dd283a0345618b38eef16b259b800495faf8))


### Bug Fixes

* **hooks:** stop printing the full session anchor to the terminal ([#228](https://github.com/scbrown/shantytown/issues/228)) ([f42903b](https://github.com/scbrown/shantytown/commit/f42903ba33f13de4dffbe65eda1f17a561e642ce))
* **notify:** interrupt only for actionable warning failures ([#177](https://github.com/scbrown/shantytown/issues/177)) ([68c29ba](https://github.com/scbrown/shantytown/commit/68c29bae2e3abc6d50700be281e1043108860f75))
* require explicit destination for source pushes ([#214](https://github.com/scbrown/shantytown/issues/214)) ([c2b463a](https://github.com/scbrown/shantytown/commit/c2b463a0ec5eb42a6d84314fb870ec8f118eccaa))

## [0.5.0](https://github.com/scbrown/shantytown/compare/v0.4.0...v0.5.0) (2026-10-12)


### Features

* --despite-hold, and refusals that say how to use it ([f2d398b](https://github.com/scbrown/shantytown/commit/f2d398b66ea41ac289b994c0a4723a1e6f3743f6))
* **advise:** predicted next-task need; hard limit 250k -&gt; 350k ([d95e9e9](https://github.com/scbrown/shantytown/commit/d95e9e925cb6bf96482cdacdabbc7e2b44b6d1a5))
* **alerts:** a declared absence is not a missing keeper — but it must be a COMMENT ([e0a1b8c](https://github.com/scbrown/shantytown/commit/e0a1b8c3d079dcfc4b0277dfd5023cb1af428d88))
* **anchor:** `st anchor --json` and a title in the published plate — a generic task context for hooks (aegis-68j0ys) ([#114](https://github.com/scbrown/shantytown/issues/114)) ([b5c4026](https://github.com/scbrown/shantytown/commit/b5c4026a13b63f1d3af7e0b44a9bd8397341c506))
* **anchor:** tell codex agents their MCP writes are POLICY, not a lost permission ([e8992a3](https://github.com/scbrown/shantytown/commit/e8992a366c0b34e29b9a142ed3d34a3250b2499b))
* capture finite private stop samples for human labelling ([a7d2970](https://github.com/scbrown/shantytown/commit/a7d2970fd33059cbe71ff4408685066d685b2e51))
* **cli:** six verbs, five groups — the st surface regrouped, old spellings aliased ([d1817e7](https://github.com/scbrown/shantytown/commit/d1817e7c6c855b2d303df3d6fab5c3542fa5c9d7))
* **cli:** six verbs, five groups — the st surface regrouped, old spellings aliased for two releases ([174d0b6](https://github.com/scbrown/shantytown/commit/174d0b65b10a592d66da09e4ac77a4b5b829b6b2))
* **codex:** pre-approve the deployment's MCP servers, so a worker's writes stop being refused ([22f3539](https://github.com/scbrown/shantytown/commit/22f35394a36ad980d878ce50da0ecd07a5efdaf4))
* **context:** measure context-window occupancy, with UNKNOWN as a real third state ([617bed5](https://github.com/scbrown/shantytown/commit/617bed5bc59e7f2ae818a0973235fe6282bedcc1))
* **cost:** bound sampling across active crew sessions ([62be25d](https://github.com/scbrown/shantytown/commit/62be25d2ca64e4d58af5a6ddca81516ae7ec57b9))
* **crew:** add advisory Jev pane-state view ([f9fac1e](https://github.com/scbrown/shantytown/commit/f9fac1efbaef5d89a4f4581c0e844e1b4f75fa9e))
* **crew:** add opt-in inferred pane-state advice ([83c8ef8](https://github.com/scbrown/shantytown/commit/83c8ef82ef2f3c35db3e3309b35958cfa40be40c))
* **cycle:** tend performs the cycle for deep checkpointed idle agents; --self cycles without a fleet tend ([#145](https://github.com/scbrown/shantytown/issues/145)) ([b1e4e59](https://github.com/scbrown/shantytown/commit/b1e4e597a6ad8bc69b968d834a96e87e28b6cf3b))
* **doctor:** diagnose Quipu write authorization without mutation ([697b353](https://github.com/scbrown/shantytown/commit/697b35395de0e94c4560627431246d9a264922cb))
* **doctor:** fail when an agent bobbin MCP serves an empty index ([c0f217a](https://github.com/scbrown/shantytown/commit/c0f217a830632a5aa7251dc9acc56032556b0191))
* **doctor:** fail when an agent's bobbin MCP serves an empty index (aegis-m8beqp) ([886e346](https://github.com/scbrown/shantytown/commit/886e346791aeffdb20672c56b4d6097e76b3cde3))
* **doctor:** report which agents actually carry the handoff hook (aegis-902vnu) ([fa2f46d](https://github.com/scbrown/shantytown/commit/fa2f46d1f902e886f86b44eb8810f1de9e5dbcd8))
* expose parser-owned bead cost receipts and metrics ([3293a19](https://github.com/scbrown/shantytown/commit/3293a19762ffa22c75b4226f0286043d02df09e5))
* **fleet:** `st fleet watch` - each administrator watches the other host's (aegis-az0a40) ([#124](https://github.com/scbrown/shantytown/issues/124)) ([0115bbe](https://github.com/scbrown/shantytown/commit/0115bbed403459a821b7d3fb96a59f89e653fd25))
* **gaming:** a Steam shader compile with no game throttles the crew but does not hold dispatch (aegis-da2tfj) ([#126](https://github.com/scbrown/shantytown/issues/126)) ([78a89ac](https://github.com/scbrown/shantytown/commit/78a89ac77531c1a632120ded852227aa03d75f4b))
* **gaming:** add weak idle activity advisory without lifting hold ([1514835](https://github.com/scbrown/shantytown/commit/151483592aefa3c189b0c069126bb10fb681254e))
* **governor:** a BALANCE view across lanes, and a stale probe that cannot drive it ([cb5209b](https://github.com/scbrown/shantytown/commit/cb5209b573c4cc07cafcfcbb5fe06253f2e18f9d))
* **governor:** add local gaming hold and reversible crew slowdown ([b7d1dee](https://github.com/scbrown/shantytown/commit/b7d1deedca4f4a4826001b9b6705e3993aa4e225))
* **governor:** export every decision and its inputs to Prometheus (aegis-ycqgyx) ([f1fe1cd](https://github.com/scbrown/shantytown/commit/f1fe1cd45bd0113ee14c9f882670667980950380))
* **governor:** seven_day spending envelope — front-loaded burst + final-days reserve (aegis-zowv5j) ([#119](https://github.com/scbrown/shantytown/issues/119)) ([11c4bab](https://github.com/scbrown/shantytown/commit/11c4babec4f005a6d5031239ee59af03dc25d7a4))
* **governor:** st crew --governor --json carries the status bar's fields (aegis-apfuey) ([#136](https://github.com/scbrown/shantytown/issues/136)) ([627c897](https://github.com/scbrown/shantytown/commit/627c897d5474c1aaafac8b33b46a152fea6d3399))
* **graph:** suggest a graph node for work that names none, and read its precision live (aegis-4hhqoe.12) ([#143](https://github.com/scbrown/shantytown/issues/143)) ([9e6ad67](https://github.com/scbrown/shantytown/commit/9e6ad67cf406e03fea175c9877b160b5c3727118))
* **guard:** gitleaks on the pushed range, chained after the scrub ([c46fb15](https://github.com/scbrown/shantytown/commit/c46fb154c75e2063d0a000e04827a75a8a11e98c))
* **guard:** gitleaks on the pushed range, chained after the scrub (aegis-0mhzqo) ([ecdacda](https://github.com/scbrown/shantytown/commit/ecdacda649da3cf4f913866cc192f79b73d76ad8))
* hand beaded designs to a role-resolved executive ([275ec0d](https://github.com/scbrown/shantytown/commit/275ec0de1da82291afc8834fb32e1dea6f30e527))
* hand beaded designs to the executive administrator ([edfa3ef](https://github.com/scbrown/shantytown/commit/edfa3efe2f840d0437fd19f6df0fae915efc5f9f))
* **handoff:** define shared cross-harness envelope ([1ba8483](https://github.com/scbrown/shantytown/commit/1ba848391a8289436e1af1218fe0509cfcb9e98f))
* **handoff:** hand off BEFORE compaction, per harness (aegis-902vnu) ([fd8577c](https://github.com/scbrown/shantytown/commit/fd8577c6c4d8534179fa90e955e60348665c430b))
* **harness:** add guarded OpenCode worker cards and local-model guidance ([#160](https://github.com/scbrown/shantytown/issues/160)) ([6171b1d](https://github.com/scbrown/shantytown/commit/6171b1df212f393a2cb26939ad8e890414f85ddb))
* **harness:** st harness — one-command conversion, and a governor that recommends it ([a595bcc](https://github.com/scbrown/shantytown/commit/a595bcc233e9e5429d5234ffa468bc21ddf0c962))
* **history:** archive transcripts on the STOP path, ahead of every blocker ([9b121a9](https://github.com/scbrown/shantytown/commit/9b121a9857fb9c64edb02383cd7b681811edbed0))
* **history:** capture agent transcripts off VOLATILE storage (aegis-xfmon3) ([03c7d49](https://github.com/scbrown/shantytown/commit/03c7d4931307eb224e2ecd6352245cd769c94c43))
* **history:** gate the timer removal — one agent's proof is not the fleet's ([7bc7479](https://github.com/scbrown/shantytown/commit/7bc7479c8048ee89770c2db03e3bfd2d553be7a7))
* **history:** log that the HOOK ran — the precondition for retiring the timer ([ab3f7fa](https://github.com/scbrown/shantytown/commit/ab3f7fa18664ed023b2f818cdb672eae0e1dcffd))
* **history:** project transcripts into an indexable corpus (xfmon3 slice 2) ([8f0a653](https://github.com/scbrown/shantytown/commit/8f0a6534b5ab1d508e781288d54243627247d863))
* **history:** publish projected transcript corpus (aegis-oeswpq) ([14ad06d](https://github.com/scbrown/shantytown/commit/14ad06db5f08a4729e263e30484f60bd0a1507ee))
* **history:** retention for the durable codex sessions root ([fb3ecdd](https://github.com/scbrown/shantytown/commit/fb3ecdd4f1d302a0e9071f6cd3a4ac9ac53282a2))
* **history:** retention that never deletes the only copy (aegis-xfmon3) ([ac4ccb0](https://github.com/scbrown/shantytown/commit/ac4ccb0923bef21200793d7ae46ef6c6db32c432))
* **history:** scope capture to one agent, for a Stop hook that costs one agent ([408309c](https://github.com/scbrown/shantytown/commit/408309cd7b8200e3615d43669394ba78b7a72b8d))
* **history:** scrubbed derivative — the only thing that gets indexed (aegis-ra6hvt) ([f923aaf](https://github.com/scbrown/shantytown/commit/f923aafe1c1e4545fba39a8db0ea5378674f2d75))
* **history:** st history — list captured transcripts, and whether the source survives ([6b9c9ac](https://github.com/scbrown/shantytown/commit/6b9c9ac456eb7903aaa05cefb8583a9c199da4a0))
* hold agents until their next Stop boundary ([4802ad3](https://github.com/scbrown/shantytown/commit/4802ad358bb7b3a510851b9c920c1e91aed68520))
* **hooks:** `st ops hooks apply`; register/unregister re-render every role file (aegis-68j0ys) ([#121](https://github.com/scbrown/shantytown/issues/121)) ([0f4ba32](https://github.com/scbrown/shantytown/commit/0f4ba327031adaf4a416df0a834abd53abee7759))
* **hooks:** generic hook bundles — declared once, rendered on every emit, checked ([#112](https://github.com/scbrown/shantytown/issues/112)) ([c70cce8](https://github.com/scbrown/shantytown/commit/c70cce8752f6a874adfc90e565d891bcedd35a17))
* **hooks:** live layer, per-agent files, cross-layer duplicates (hook bundles increment 2) ([#113](https://github.com/scbrown/shantytown/issues/113)) ([5f3f6ca](https://github.com/scbrown/shantytown/commit/5f3f6cab9001e8e872f7e9ee2c1888296a8282fa))
* **hooks:** migration-safe rendering — identical hooks render once, $HOME forms compare equal ([#115](https://github.com/scbrown/shantytown/issues/115)) ([bfd1015](https://github.com/scbrown/shantytown/commit/bfd1015366b66a972481e1997a5d78f6d31b2c0d))
* **hooks:** SessionStart runs st anchor + role startup; hooks check verifies it (aegis-7edci3) ([#134](https://github.com/scbrown/shantytown/issues/134)) ([0e04a84](https://github.com/scbrown/shantytown/commit/0e04a849cbcb93d43de125fd5b267fdbcde1cba9))
* **hooks:** the firing layer — has each registered hook actually RUN? (aegis-68j0ys) ([#117](https://github.com/scbrown/shantytown/issues/117)) ([6c8636d](https://github.com/scbrown/shantytown/commit/6c8636d5dc4bbb58c813a13d916648c3bc5a50d5))
* **init:** choose unattended permissions when creating a deployment ([496e000](https://github.com/scbrown/shantytown/commit/496e000b869c5e970dcff45479e49ffc844ba239))
* **init:** offer explicit unattended permissions for new cards ([ff3294f](https://github.com/scbrown/shantytown/commit/ff3294fa293551b15a55c694661d28f15aab7755))
* **jobs:** declared scheduled and event-driven jobs, evaluated by tend ([77ee3df](https://github.com/scbrown/shantytown/commit/77ee3df26f2881a101ba9d45b4b832ab3c77ac42))
* **jobs:** declared scheduled and event-driven jobs, evaluated by tend ([d54294c](https://github.com/scbrown/shantytown/commit/d54294cea627a2d8e62851d8d35f9cdc2d78a34c))
* **multi-host:** cards carry a host, roles sync is host-scoped and never demotes the administrator, delivery routes by host (aegis-5du1bz) ([0889507](https://github.com/scbrown/shantytown/commit/08895073e22d040b2ebe79d64582c80b6f3e54d7))
* **multi-host:** cards carry a host, roles sync is host-scoped and never demotes the administrator, delivery routes by host (aegis-5du1bz) ([a1a515d](https://github.com/scbrown/shantytown/commit/a1a515d0e6057ea66fa01d6bb1c696d30338871c))
* **panemem:** bound the LAUNCHED pane, never the launcher (aegis-0j0n1n) ([256452b](https://github.com/scbrown/shantytown/commit/256452bcc732750cbd96228b118d069cc08c8b14))
* **panemem:** record every pane-ceiling outcome to a file that outlives the pane (aegis-0j0n1n) ([4046915](https://github.com/scbrown/shantytown/commit/40469153932d34217c31f1ad0aabc3fc44489c6d))
* provision file-only credentials per agent ([32b17f9](https://github.com/scbrown/shantytown/commit/32b17f9537eba5b426fe8fe2b44ee34d06c88ef9))
* **provision:** project canonical Quipu tooling into both harnesses ([922d025](https://github.com/scbrown/shantytown/commit/922d025ca66da96627f86ec974dd308d210f7c74))
* **provision:** refuse to emit a direct quipu MCP entry without headersHelper (aegis-g034ts) ([#132](https://github.com/scbrown/shantytown/issues/132)) ([427db1b](https://github.com/scbrown/shantytown/commit/427db1bcc5d483cf4d5d4c68cd4d7865aa690a21))
* **release:** publish verified wheel and source checksums ([#196](https://github.com/scbrown/shantytown/issues/196)) ([c711a07](https://github.com/scbrown/shantytown/commit/c711a077aff1521720a56373cf9273a65d7f839c))
* report weak task ordering without changing strict verdicts ([7fb2f31](https://github.com/scbrown/shantytown/commit/7fb2f3181e149aa6e7142219b42231a98a8a28a3))
* scaffold second hosts and enforce host-sync protocol floors ([280636f](https://github.com/scbrown/shantytown/commit/280636f90c975e76ad3c7a85c2b440cf494de28a))
* **scrub-guard:** dispatch pre-push.d so other push guards can exist (aegis-tnpf6h) ([bad8c52](https://github.com/scbrown/shantytown/commit/bad8c52c91e33105dff8f349226967021cc0feb4))
* st agent advise — keep-or-cycle at a handoff, with a call-in seam ([2b5a1d0](https://github.com/scbrown/shantytown/commit/2b5a1d039c4b19da812a49da565c8dec5a7e7024))
* **tend:** consume chaski workitem-unblocked events; correct stale blocked status ([#129](https://github.com/scbrown/shantytown/issues/129)) ([b0c0d65](https://github.com/scbrown/shantytown/commit/b0c0d65c38e51b4d8350e2f17142a31c7a27a249))
* **tend:** st fleet tend --install writes a launchd agent on macOS ([b295a17](https://github.com/scbrown/shantytown/commit/b295a17e5e9b8f8322ad2f57bd2c2e5d0045c699))
* **tend:** surface deferrals whose date lapsed or condition is met (aegis-boj8a2) ([5651b0c](https://github.com/scbrown/shantytown/commit/5651b0c522959ddc89fac2280b6b99e82c263bfa))
* **tier:** role set writes a declared router as itself (vj3uet PR B) ([#149](https://github.com/scbrown/shantytown/issues/149)) ([f3d559f](https://github.com/scbrown/shantytown/commit/f3d559f0a04e618d34f34fd38f85c891c1465da2))
* **tier:** stop-recipient eligibility is a trait, not a literal (vj3uet PR A) ([#147](https://github.com/scbrown/shantytown/issues/147)) ([ba57256](https://github.com/scbrown/shantytown/commit/ba57256ceebb4c8ea78d2ca722025d797cbf2b02))
* **tracker:** seeds backend (SdTracker), opt-in via SHANTY_BACKEND=seeds (aegis-w3k75d.15) ([#144](https://github.com/scbrown/shantytown/issues/144)) ([7af3ee8](https://github.com/scbrown/shantytown/commit/7af3ee8f4d5f71b006c29e8900bea898e184ea61))
* warn agents about possible duplicate work before create ([5115b23](https://github.com/scbrown/shantytown/commit/5115b237fd57edda18b2fbb266df6e9214c8916e))


### Bug Fixes

* apply per-card governor admission to both haul feeds ([4b9c008](https://github.com/scbrown/shantytown/commit/4b9c00819453f7f8c06006fd18eb56fcd624a43b))
* **beads:** detect unreadable deps on what br HANDS US, not on a count it never sends (aegis-kt7jr) ([906b7ea](https://github.com/scbrown/shantytown/commit/906b7ea30e26adb21d1f68cb7f931969d17271ab))
* bound shader-only gaming evidence so Steam maintenance can't hold the town ([ff02f67](https://github.com/scbrown/shantytown/commit/ff02f67ba2e50789b2dc75cf17dd9e8b20684303))
* capture metrics on fresh hosts without an MCP kit ([676cf13](https://github.com/scbrown/shantytown/commit/676cf139a7d260c46080557ef71ff3d43afbb885))
* carry configured capture group into agent launch children ([#176](https://github.com/scbrown/shantytown/issues/176)) ([308623f](https://github.com/scbrown/shantytown/commit/308623f38e23dc47036e7f3540b81444dfd419f7))
* **ci:** Book deploy and PR builds no longer cancel each other (aegis-z8sdri) ([2fd90bb](https://github.com/scbrown/shantytown/commit/2fd90bb194afec9d60c3396dc29b6c9196e8dc42))
* **ci:** Book deploy and PR builds no longer cancel each other (aegis-z8sdri) ([df79dda](https://github.com/scbrown/shantytown/commit/df79ddac08d1262ebca894af845f1ab009681705))
* **codex:** a stale lock whose recorded PID does not exist needs no ten-minute wait ([060f725](https://github.com/scbrown/shantytown/commit/060f7254d29864d0eb93ed57dd7f8cc6f230fa78))
* **codex:** contain remote-control updater (aegis-z50a0z) ([f9893a3](https://github.com/scbrown/shantytown/commit/f9893a3a96d5ce4c3f58e81710a2891581bddd6f))
* **codex:** deliver startup anchor with initial inbox context ([#157](https://github.com/scbrown/shantytown/issues/157)) ([3b957df](https://github.com/scbrown/shantytown/commit/3b957df50337e4deda14c7b43a89a0b3a2f7b5d3))
* **codex:** isolate updater pointer per card (aegis-z50a0z) ([8ced2f8](https://github.com/scbrown/shantytown/commit/8ced2f820c7f367c04f0557e4374c3f4c6bd2296))
* **codex:** keep fresh hosts launchable without standalone relay ([4e0053a](https://github.com/scbrown/shantytown/commit/4e0053a6e8bd39773366d9875d480caf9eecbc57))
* **codex:** keep PATH shim off card runtime (aegis-xhdizm) ([518f4ab](https://github.com/scbrown/shantytown/commit/518f4abae8ea207d4f54566840c798c1d360a60d))
* **codex:** launch locally when managed relay payload is missing ([65942d4](https://github.com/scbrown/shantytown/commit/65942d4a3307fb7602b26837c161529f216c5d3d))
* **codex:** put rollouts on durable storage instead of racing a reboot ([87504e1](https://github.com/scbrown/shantytown/commit/87504e19a4e6a9b772ccc1767539dad84d57cb2a))
* **codex:** refuse launches below the selected model version floor ([#175](https://github.com/scbrown/shantytown/issues/175)) ([ed600e6](https://github.com/scbrown/shantytown/commit/ed600e6bde8d7072b054e4789dcda71710b04e21))
* **codex:** repair role-shared standalone pointer (aegis-z50a0z) ([ec1244f](https://github.com/scbrown/shantytown/commit/ec1244f853cc360646d33e42ed68403f473720e8))
* **codex:** resolve login links before role auth provisioning ([#171](https://github.com/scbrown/shantytown/issues/171)) ([1d24f80](https://github.com/scbrown/shantytown/commit/1d24f800355546da818edcdba4779a576d38760a))
* **codex:** restore local launch fallback for fresh hosts ([6188073](https://github.com/scbrown/shantytown/commit/6188073782108cd6111a2fae17385b219c25fd1f))
* **codex:** SHANTY_CODEX_MCP_APPROVE must revoke, not only grant (aegis-n549ii) ([ac54b91](https://github.com/scbrown/shantytown/commit/ac54b9113a47ce2c03dc0b14c6f0443d0cf42a7f))
* **codex:** the card described the pre-h3zyq0 world, not the deployment's (aegis-n549ii) ([f5aaefa](https://github.com/scbrown/shantytown/commit/f5aaefa7f1dbdd651e4d37a44eab6b0653b50cfb))
* **codex:** wait for confirmed remote-control readiness before attach ([b56412a](https://github.com/scbrown/shantytown/commit/b56412a0046d49d2a9c7b01adb0d7ae6e895318e))
* **codex:** wait for daemon readiness before attaching the TUI ([1f9a23e](https://github.com/scbrown/shantytown/commit/1f9a23e0bda9d795e0d924020333198f06c2406b))
* **context:** expose coverage gaps across the whole crew ([c6255ac](https://github.com/scbrown/shantytown/commit/c6255acf396738ad55a1c8d1578de252abcd9051))
* **copy:** prescribe br in tracker guidance (aegis-yfc4p) ([df38009](https://github.com/scbrown/shantytown/commit/df380098eb7804ad8090741e69095857dd5072ef))
* **copy:** prescribe br in tracker guidance (aegis-yfc4p) ([7897125](https://github.com/scbrown/shantytown/commit/7897125df6ee2fa89f8152003517a03f5594ae72))
* **cost:** bind rotating metrics to parser source identity ([#155](https://github.com/scbrown/shantytown/issues/155)) ([e642826](https://github.com/scbrown/shantytown/commit/e64282697397bdbd646c4794769a7e49de39278c))
* **cost:** keep paused sampling health observable ([10fc128](https://github.com/scbrown/shantytown/commit/10fc1285d936181063a88703ccb6882efd476348))
* **crew:** --trees was disabled by exactly the outage that makes it necessary ([9628bfd](https://github.com/scbrown/shantytown/commit/9628bfde084d53f34b5b4b79148cd77c683f487d))
* **crew:** a REFUSED cycle request is not a cycle in flight (aegis-7xptd5) ([768297f](https://github.com/scbrown/shantytown/commit/768297f3f216b2543a1afd39de8cb04d9496638d))
* **crew:** a WORKING codex pane read idle, and a request state blanked the pane read ([86c02b3](https://github.com/scbrown/shantytown/commit/86c02b3c9ae45ca360d4ed9ceb393d2d0bfa47bc))
* **crew:** an agent at its session ceiling is not idle ([a5f569d](https://github.com/scbrown/shantytown/commit/a5f569dac89b268db038b88eb5adaa1e9e386252))
* **crew:** one spelling of what tend does to a stopped agent (aegis-5gbshs) ([6f34943](https://github.com/scbrown/shantytown/commit/6f34943dbc09cf0d398d2f4745e08ef8f1915583))
* **crew:** qualify phantom loss counts from unverified refs ([5f2e604](https://github.com/scbrown/shantytown/commit/5f2e6043671b0119da144ee88b84fa1983913f8a))
* **crew:** redact pane evidence before external inference ([31f0f66](https://github.com/scbrown/shantytown/commit/31f0f667cb45ad88d2e5b6b896c5bfb9881d7b95))
* **cycle:** a --self --no-in-place request relaunches instead of clearing in place (aegis-2fxldr) ([#142](https://github.com/scbrown/shantytown/issues/142)) ([27b4001](https://github.com/scbrown/shantytown/commit/27b4001b677e1fbd4a04a757e92429481eb119ed))
* **cycle:** a dead remote blocked every agent's cycle, on trees with nothing to lose ([cf74d18](https://github.com/scbrown/shantytown/commit/cf74d1832312d7183a46734f4dba13fff6f41a68))
* **cycle:** a pending cycle request ages out of reading as in flight (aegis-az0a40.1) ([#128](https://github.com/scbrown/shantytown/issues/128)) ([1ede240](https://github.com/scbrown/shantytown/commit/1ede240dcd8822bd49e54ecb6196df49d5bc6ac5))
* **cycle:** accept the dim Codex placeholder as empty input ([#172](https://github.com/scbrown/shantytown/issues/172)) ([d629f4e](https://github.com/scbrown/shantytown/commit/d629f4ec27bab69673d168e355831cc9534d26f3))
* **cycle:** accept the single plate WorkItem (aegis-y062io) ([20dd1d2](https://github.com/scbrown/shantytown/commit/20dd1d2c5fc117e5f02f07cc6c49cc59934d4ea4))
* **cycle:** accept the single plate WorkItem (aegis-y062io) ([622c386](https://github.com/scbrown/shantytown/commit/622c386b44273043b1dfc064c3f0e745d12ca360))
* **cycle:** honor fork publication and preserve sessions on refusal ([652f4bc](https://github.com/scbrown/shantytown/commit/652f4bc219cbccdd784f79082d1d7fd36384d98a))
* **cycle:** preserve recovery across push authority and install dirt gates ([aa2fc71](https://github.com/scbrown/shantytown/commit/aa2fc71dceeefdaf351f815508d3a95ece832ad7))
* **cycle:** resume after unreadable plates and refresh session context ([#197](https://github.com/scbrown/shantytown/issues/197)) ([82fef87](https://github.com/scbrown/shantytown/commit/82fef87c8029d46a5a7b2408a6a518ce211cc689))
* **cycle:** retain checkpoint authority across haul changes ([#209](https://github.com/scbrown/shantytown/issues/209)) ([3cd0a82](https://github.com/scbrown/shantytown/commit/3cd0a8250beb95e23524717fdfe5d1f3b9f33512))
* **cycle:** untracked files no longer refuse a cycle (aegis-4hwpdb) ([dfbe896](https://github.com/scbrown/shantytown/commit/dfbe896fd7a0b2364644bdb8ab29b222e67f1f09))
* **cycle:** verify fork publication and preserve sessions on admission refusal ([f3ba170](https://github.com/scbrown/shantytown/commit/f3ba170ad0cf7b9ec09038d21b824d23676189fc))
* **defer:** a bare --until DATE is a DAY, not an instant — every plain defer cried wolf ([9ab8ad9](https://github.com/scbrown/shantytown/commit/9ab8ad9cc996d0fb881c6debbecb9411e784b69f))
* **defer:** match br time format in dry runs (aegis-z7zllh) ([113c8c4](https://github.com/scbrown/shantytown/commit/113c8c4ff7cb2f2c15eb6f766fdedc6c01ed9e32))
* **deferrals:** a written-but-unparseable `resume_when:` says CORRECT, not ADD (aegis-hm8994) ([3996b8a](https://github.com/scbrown/shantytown/commit/3996b8a3647b7ac3042a0e20e795cb0426b30eeb))
* **deferrals:** report deferrals that carry NO resume condition (aegis-hm8994) ([eec50fc](https://github.com/scbrown/shantytown/commit/eec50fcd22266a2a8f16ea988871239bc0df0a9e))
* **deferrals:** the blind set is DEFERRED beads only, and never inbox pointers (aegis-hm8994) ([1ad607c](https://github.com/scbrown/shantytown/commit/1ad607cd3ae02c6ec07d8a6d806615faf50a39fc))
* **deferrals:** treat `parked:by-design` as a decision, not a missing condition (aegis-hm8994) ([3a448bf](https://github.com/scbrown/shantytown/commit/3a448bfeb5d93828e23e303539fe4ab3c83ca5bf))
* **defer:** refuse a two-blocker deferral instead of silently keeping one (aegis-4xwfzw) ([daa3326](https://github.com/scbrown/shantytown/commit/daa3326fba52043b171dcbe23a1773057a6aa9eb))
* **defer:** refuse a two-blocker deferral instead of silently keeping one (aegis-4xwfzw) ([f35868d](https://github.com/scbrown/shantytown/commit/f35868d8edbf5467b9297ad90c0788bd07f0a55c))
* **defer:** replace the active resume marker on re-deferral ([#193](https://github.com/scbrown/shantytown/issues/193)) ([0cd82db](https://github.com/scbrown/shantytown/commit/0cd82db9ccbce91713816d1518087eae8a64adf5))
* **doctor:** read the nested file count a remote-mode bobbin MCP returns ([d883644](https://github.com/scbrown/shantytown/commit/d883644013e05a73b84b6d1db4a3c714d42a3b84))
* **doctor:** report malformed endpoints without crashing ([e6cafe4](https://github.com/scbrown/shantytown/commit/e6cafe44dce73586bc9aa90cb39065278827d78a))
* **dream:** only a live, unassigned CYCLE holds the dream queue; spread cycles across agents (aegis-qx96wr, aegis-2idcev) ([#148](https://github.com/scbrown/shantytown/issues/148)) ([cf2ac64](https://github.com/scbrown/shantytown/commit/cf2ac640faee5adb7d4bf746f9967a0a2b3c5fea))
* **emit:** give the SessionStart briefing a time ladder (per-call &lt; total &lt; parent) ([#104](https://github.com/scbrown/shantytown/issues/104)) ([55c74d4](https://github.com/scbrown/shantytown/commit/55c74d4c283f710c6e3250c80aba7b85465bd5ff))
* **events:** persist WHY a stop rose, not just that it did (aegis-jms5s8) ([519bf6a](https://github.com/scbrown/shantytown/commit/519bf6ae3175a3806c72a9694d9ba84adfe90e48))
* exclude operator-only ready work from feed alerts ([#183](https://github.com/scbrown/shantytown/issues/183)) ([d43e108](https://github.com/scbrown/shantytown/commit/d43e1089ab7fac2e78710c096cfd28c848380dd0))
* explain first-launch settings repair and macOS limitations ([73d493b](https://github.com/scbrown/shantytown/commit/73d493b09b7b4aba901a8ec1166ebfc1edc3e522))
* **feed:** the coordinator's feed list offered work nobody could do (aegis-uejki1) ([#38](https://github.com/scbrown/shantytown/issues/38)) ([58c5136](https://github.com/scbrown/shantytown/commit/58c513693fbb59bc3da6ec8b4f2748fc6b48c5bb))
* **feed:** the haul feed reads every configured store; an extra store degrades loudly ([#140](https://github.com/scbrown/shantytown/issues/140)) ([6542324](https://github.com/scbrown/shantytown/commit/654232431a6f39794f98f5ba0c49a377720e0d43))
* **fleet watch:** never persist "unresolved" as the peer; heal state it poisoned (aegis-emretk) ([#135](https://github.com/scbrown/shantytown/issues/135)) ([0c59997](https://github.com/scbrown/shantytown/commit/0c59997dc8fc413fe42690db8c5e8c49ea16f799))
* **gaming:** a shader batch gap must not restart the ceiling clock (aegis-6ikuk8) ([be07b12](https://github.com/scbrown/shantytown/commit/be07b1223f0cf3fee24c68eccd5269a7e01df1f1))
* **gaming:** a Steam tool does not hold the fleet; lift only on a named non-game type or AppId (aegis-syw2fv) ([#127](https://github.com/scbrown/shantytown/issues/127)) ([e896d01](https://github.com/scbrown/shantytown/commit/e896d011ca3b166e8fd4828286d187838c7750e6))
* **gaming:** verify reparented runtime ownership before slowdown ([8fe100e](https://github.com/scbrown/shantytown/commit/8fe100e43df784910c395eb5fe40688fb0c420b3))
* give the first game after shaders its own launch grace ([1191457](https://github.com/scbrown/shantytown/commit/119145708da36155617d2e25d0cb704b4c395fde))
* **go:** preserve reassignment override in dry-run triage ([#100](https://github.com/scbrown/shantytown/issues/100)) ([1f3a987](https://github.com/scbrown/shantytown/commit/1f3a9874273bd9ffbae42ce9119c93631a33517d))
* **governor-metrics:** publish st_agents_stopped_deliberate at 0 in the steady state ([cb23bb4](https://github.com/scbrown/shantytown/commit/cb23bb496aa95c25d1d9c21f5230887311622e16))
* **governor:** a 400 from the pushgateway threw away the reason (aegis-8dqzc6) ([857103b](https://github.com/scbrown/shantytown/commit/857103bd0ccb83ece7da6b2ca48dc8053c414eb2))
* **governor:** a counter that appears only on failure is a panel that reads green ([ef4b9fc](https://github.com/scbrown/shantytown/commit/ef4b9fc318f655353f1c2b7c2da929aaba2f3fa6))
* **governor:** a DRAIN is taken back when its window resets, and quotes its own window (aegis-l2m4t2) ([#120](https://github.com/scbrown/shantytown/issues/120)) ([25ee840](https://github.com/scbrown/shantytown/commit/25ee840be64dcaf206ddd3cf84b33c8739f40c99))
* **governor:** a just-reset window is WIDE OPEN, not unrated (aegis-lvfm5) ([f04ca6d](https://github.com/scbrown/shantytown/commit/f04ca6deeb9698a7d2ca008c28c806e8b2376c55))
* **governor:** a just-reset window is WIDE OPEN, not unrated (aegis-lvfm5) ([cb76fe4](https://github.com/scbrown/shantytown/commit/cb76fe4f8dec91da4345b05f3b8bc2c1718632c3))
* **governor:** identify real Codex control servers (aegis-na79wb) ([8f1bd4a](https://github.com/scbrown/shantytown/commit/8f1bd4a82049845ba8e463efd05c8688d4719948))
* **governor:** lane accounting follows the process, not the card (aegis-93fajy) ([104a9e1](https://github.com/scbrown/shantytown/commit/104a9e11c5dc4acf5b0f2299fd850161f2e157e6))
* **governor:** no verdict keeps the drain ledger, like a lost signal (aegis-l2m4t2 review nit) ([#122](https://github.com/scbrown/shantytown/issues/122)) ([d34a507](https://github.com/scbrown/shantytown/commit/d34a5070ee5ec118185958a148d3743c1fb37d49))
* **governor:** preserve the existing OAuth rotation grace ([21dbd4b](https://github.com/scbrown/shantytown/commit/21dbd4bfe0cbd40aa94198e25540a5ce05523977))
* **governor:** read the gateway credential from its file, and from [env] ([367cbf9](https://github.com/scbrown/shantytown/commit/367cbf9284fc0506ead8c5b9eaa2231eaa1277cb))
* **governor:** reap wedged per-agent Codex daemons (aegis-p6ebko) ([e9e6ac7](https://github.com/scbrown/shantytown/commit/e9e6ac713acecd12f45c7d3dd16b75c72f7c9967))
* **governor:** stop discarding the reader's own diagnosis (aegis-tq8um5) ([e5d1f7e](https://github.com/scbrown/shantytown/commit/e5d1f7ef194ebba0b5a6543b4c5ce47e96161106))
* **governor:** tolerate bounded cached usage after probe stalls ([c5688b5](https://github.com/scbrown/shantytown/commit/c5688b5284149f99c75d9bf4269761d55457c328))
* **governor:** tolerate bounded cached usage after probe stalls ([64bda16](https://github.com/scbrown/shantytown/commit/64bda16b76f2511ddea1f8a1c81dcf94e0dffb93))
* **governor:** tolerate bounded OAuth rotation gap ([a168a8d](https://github.com/scbrown/shantytown/commit/a168a8db6e9f6011b3555ab7635469f61299e6bf))
* **governor:** two tiers in one window 400ed the WHOLE telemetry pass ([2d3bf95](https://github.com/scbrown/shantytown/commit/2d3bf95fd257b943dd0c317817ee9bfc19254855))
* **guard:** my own comments republished the identifier the commit removed (aegis-63rhri) ([4e4f0f1](https://github.com/scbrown/shantytown/commit/4e4f0f1a4d1e51dfb752c289297c3359a4f46489))
* **guard:** quoting the directive verbatim reproduced what it tells you to scrub (aegis-63rhri) ([d66fe4d](https://github.com/scbrown/shantytown/commit/d66fe4da3980ce469fd0bee686fe7698860ecec4))
* **guard:** the internal-identifier ratchet could not see a bare hostname (aegis-63rhri) ([6554198](https://github.com/scbrown/shantytown/commit/655419875b3fd963de6142e2dcb98f30e57addae))
* **harness:** require target model when converting an explicit model card ([#173](https://github.com/scbrown/shantytown/issues/173)) ([49b80cb](https://github.com/scbrown/shantytown/commit/49b80cb217f7814b54f54ae83baa50bfe619f6ce))
* **haul:** a LEAD's haul must self-feed too, on every harness ([8697585](https://github.com/scbrown/shantytown/commit/86975856008d77f598bf8d56a628806c400e983e))
* **haul:** an in_progress bead parked by a future defer_until is not an active anchor (aegis-1d3fze) ([#131](https://github.com/scbrown/shantytown/issues/131)) ([e033507](https://github.com/scbrown/shantytown/commit/e0335076e77a172b6fee7f8d5dbf7168e4190da5))
* **haul:** exclude anchor-labelled referents from assigned queues ([688f6e2](https://github.com/scbrown/shantytown/commit/688f6e209ef74751652f88f2de1634b5201c3ad6))
* **haul:** rearm changed work and honour deliberate holds ([66931eb](https://github.com/scbrown/shantytown/commit/66931eb39f6cc38dd4af30ef8affa01aa9c22b5f))
* **haul:** tend must feed an idle LEAD its own ready haul, on every harness ([7ab14ef](https://github.com/scbrown/shantytown/commit/7ab14ef878cf78c7438d61a9bfd018235624a0f0))
* **history:** capture transcripts on the KILL paths, where no Stop hook fires ([4b997c9](https://github.com/scbrown/shantytown/commit/4b997c967705a504381e5493f78e4cad72987b4f))
* **history:** emit Bobbin archive records ([d2349ae](https://github.com/scbrown/shantytown/commit/d2349ae78be7f84277af0cf5b5051c68b5f47049))
* **history:** exclude tool results from transcript corpus ([a74fdc6](https://github.com/scbrown/shantytown/commit/a74fdc66183359fb6e7478b6c5c25ae31c3a121a))
* **history:** invalidate stale transcript projections ([3a176c7](https://github.com/scbrown/shantytown/commit/3a176c7a501eeae0c09f2814effa42e822d0f3a3))
* **history:** omit mirrored tool result payloads too ([fe4b23e](https://github.com/scbrown/shantytown/commit/fe4b23e2b794b145f4e147a426443c2c8ea79cd0))
* **history:** omit tool results from scrubbed derivatives ([7d8501f](https://github.com/scbrown/shantytown/commit/7d8501f74ffa008084727b73eae665e2cc1829eb))
* **history:** redact complete private-key envelopes ([d636682](https://github.com/scbrown/shantytown/commit/d6366822556273e9ce80f50085fe1f0b1420891b))
* **history:** redact private-key bodies with their PEM envelopes ([f031fac](https://github.com/scbrown/shantytown/commit/f031fac19fa39499ddfd9b77581822e3085a7b50))
* **history:** the timer gate was Python named .sh, and inert when run as a program ([d75e362](https://github.com/scbrown/shantytown/commit/d75e362d5741bb13afd2aff4c09f26312e3cf470))
* hold gaming governor through shader compilation and launch gaps ([f3b3904](https://github.com/scbrown/shantytown/commit/f3b39041aa3ef8bda959c7aca83f215826aab1f6))
* **hooks:** a Stop hook's stdout is a protocol channel — send the children to stderr ([2d41d53](https://github.com/scbrown/shantytown/commit/2d41d538eb43bda71d700b2a4820698e84307aba))
* **hooks:** allow explicit delegation of Yupana to the Bash guard ([#153](https://github.com/scbrown/shantytown/issues/153)) ([7bf3826](https://github.com/scbrown/shantytown/commit/7bf38262a5a1c39f1f2678cf1f34cd25a30c21e8))
* **hooks:** idle is not silent — firing needs a carrier that was working (aegis-68j0ys) ([#118](https://github.com/scbrown/shantytown/issues/118)) ([a9246b7](https://github.com/scbrown/shantytown/commit/a9246b7e98b750d8ff31629f94069a2738f09d70))
* **hygiene:** tracker ids out of shipped strings, pane knobs into the table ([dc5a9c3](https://github.com/scbrown/shantytown/commit/dc5a9c3dfb84cd2339e9dab82a972bc1dcb98854))
* **inbox:** bound the startup batch so a large backlog can DRAIN ([b32859d](https://github.com/scbrown/shantytown/commit/b32859d258d909279a077f0761e17ad4235b7d40))
* **inbox:** deliver across hosts when the graph is unavailable ([67e57c8](https://github.com/scbrown/shantytown/commit/67e57c834800192dbf989913fe12df31f2e86910))
* **inbox:** nudge an off-host durable recipient through the peer, never say "not live" (aegis-az0a40) ([#123](https://github.com/scbrown/shantytown/issues/123)) ([2af2f5b](https://github.com/scbrown/shantytown/commit/2af2f5bbc09e3e5e7c56839122b5ebb1a94ad0fc))
* **inbox:** one slow close no longer abandons a batch ack (aegis-6sws17) ([d66847f](https://github.com/scbrown/shantytown/commit/d66847f5f3161f55e1ac585a66963dcc60bb3275))
* **inbox:** one slow close no longer abandons a batch ack (aegis-6sws17) ([b305b62](https://github.com/scbrown/shantytown/commit/b305b62d33c2b94a818e4eb45d2f76e7c191b0b2))
* **inbox:** print the body of an UNCONFIRMED close too (aegis-6sws17, [#93](https://github.com/scbrown/shantytown/issues/93) review) ([e519bd8](https://github.com/scbrown/shantytown/commit/e519bd80a52bb11aa040140b695342be7b518baa))
* **inbox:** resolve peers through files when the graph is unavailable ([f9ee122](https://github.com/scbrown/shantytown/commit/f9ee122e7d0fe76f2cdf8c23cf863a1760160dd4))
* **journal:** carry the resolved store into cron-driven sends (aegis-0681f6) ([91fee43](https://github.com/scbrown/shantytown/commit/91fee436bf79ba27802b0e273ebef02c3088c2b8))
* **journal:** carry the resolved store into cron-driven sends (aegis-0681f6) ([0dfeb46](https://github.com/scbrown/shantytown/commit/0dfeb46b49273d8496a4821b14da9390fd80ed13))
* **keep-current:** set the projected tooling block aside across the ff-pull (aegis-6s9lxf) ([236f4fb](https://github.com/scbrown/shantytown/commit/236f4fb475560f5f3730508b64b2db37ff38f153))
* **launcher:** carry declared model into agent child processes ([#167](https://github.com/scbrown/shantytown/issues/167)) ([f0e722b](https://github.com/scbrown/shantytown/commit/f0e722b2928d953dee9b87adf8420e3ba42ea8e1))
* let launch observation outlast Codex readiness ([54f674c](https://github.com/scbrown/shantytown/commit/54f674c6418c25a53ea3f72e4adb706052e32471))
* let launch observation outlast Codex readiness ([06ed9f6](https://github.com/scbrown/shantytown/commit/06ed9f63d2cbd438b95b30d4822145150cdf48f9))
* name the configured board transport in dispatch instructions ([4af9460](https://github.com/scbrown/shantytown/commit/4af946097324199462ec50c7a7fe21bafce431e5))
* **panemem:** a scope may be capped only if it is THAT PANE'S ALONE ([cc9d984](https://github.com/scbrown/shantytown/commit/cc9d984ba9adc765ccb722954aa2c220be9512cd))
* **panemem:** strip a stale D-Bus guid at launch, or every ceiling is a no-op (aegis-ihl7ie) ([3407b7c](https://github.com/scbrown/shantytown/commit/3407b7c37f932b594b5dbf78cf5797c1c6c40ea6))
* **panemem:** strip the D-Bus guid by address GRAMMAR, not by string surgery ([bbb6d8a](https://github.com/scbrown/shantytown/commit/bbb6d8a1cafc947d3744296dd51177a3eb5a85ba))
* **panemem:** wait for the pane's scope to become ITS OWN, not just to differ from the caller's ([47de8ff](https://github.com/scbrown/shantytown/commit/47de8fff09d733b855c2877422abda9d8c8617cf))
* permit one checksum-pinned public artifact through scrub guard ([95f7868](https://github.com/scbrown/shantytown/commit/95f78689dd1d7e55da86ac45a1be26ce21daf6e8))
* **plate:** an unreadable extra store must not kill the plate reader (aegis-r2isg seam) ([d0d1a59](https://github.com/scbrown/shantytown/commit/d0d1a599ae26626c5823e8ecd57ea4c5e0ce8481))
* **plate:** an unreadable extra store must not kill the plate reader (aegis-r2isg seam) ([384a28f](https://github.com/scbrown/shantytown/commit/384a28fdbbb10254d1b190f493c43f2011cbd767))
* **plate:** deferral is a FIELD on br, and the plate readers still tested the status ([f8204f1](https://github.com/scbrown/shantytown/commit/f8204f136a931971155a1e5abc63b77ace9a8124))
* **plate:** prefer READY work, and say so when nothing ready is on the plate (aegis-fxx3y) ([357b92c](https://github.com/scbrown/shantytown/commit/357b92c981e40431b7787f6ae8c982638e0a2790))
* **plate:** prefer READY work, and say so when nothing ready is on the plate (aegis-fxx3y) ([9a7d5be](https://github.com/scbrown/shantytown/commit/9a7d5be2893d3df48b8669c7729abd1adce82b54))
* **pre-edit:** one constant owns the guard's time ladder, ordered and asserted ([fc22b02](https://github.com/scbrown/shantytown/commit/fc22b02b269635763b34560e2876ba32ed621608))
* **pre-edit:** one constant owns the guard's time ladder, ordered and asserted (aegis-wiv6ih) ([145ba6c](https://github.com/scbrown/shantytown/commit/145ba6c2ee54ee369b0e30376af738bf20b9a782))
* **precompact:** bound the checkpoint suppression by RECENCY, not only by window (aegis-ugztez) ([f3e829d](https://github.com/scbrown/shantytown/commit/f3e829dc81a01a0b63d081b171e2728fc1e0be6a))
* preserve unknown deliberate-stop counts on read failure ([795c92e](https://github.com/scbrown/shantytown/commit/795c92e37bb4509166a64649ca6da3144d993c4e))
* preview and guard all role sync fields ([f7c68db](https://github.com/scbrown/shantytown/commit/f7c68db519c8521ab5d9b69532f65d2d7e547b74))
* preview and guard role stack and domain sync changes ([b87c391](https://github.com/scbrown/shantytown/commit/b87c391f74ef67ac599e4ab434dfddfb783bc78b))
* **provision:** a runtime obeying the projection was reported unlinked (aegis-c64jfe) ([803aee4](https://github.com/scbrown/shantytown/commit/803aee45762d542f762d5b5e713482a89e8def0b))
* **provision:** also flag a quipu-NAMED direct entry at an IP or localhost (aegis-w35nwd) ([#133](https://github.com/scbrown/shantytown/issues/133)) ([d5da9c4](https://github.com/scbrown/shantytown/commit/d5da9c4710e164c3890490a8c22255e20dc7148e))
* **provision:** drop workspace hooks the role file owns — no re-duplication of registered bundles ([#116](https://github.com/scbrown/shantytown/issues/116)) ([2074ac1](https://github.com/scbrown/shantytown/commit/2074ac15f30035429d935698e66323081480e16b))
* **provision:** keep Claude MCP consent aligned with the manifest ([2bb68b5](https://github.com/scbrown/shantytown/commit/2bb68b5d995bdd6963db4e2c8fdc6ec5fae1b9a1))
* **push:** refuse to push a branch the worktree is not on ([61fc835](https://github.com/scbrown/shantytown/commit/61fc83556024ae291268745cb23897d0846c3074))
* **push:** refuse to push a branch the worktree is not on (aegis-8ijj33) ([7e48ed5](https://github.com/scbrown/shantytown/commit/7e48ed513dc4f639ebdac5391b95f15abd0926f1))
* **push:** resolve source aliases before worktrees (aegis-9lpovh) ([97b66ab](https://github.com/scbrown/shantytown/commit/97b66abe94e078be6bf53010a1e8748bbc102c4b))
* **readme:** update the test badge — my 6 new tests tipped the drift guard past 20% ([85b5598](https://github.com/scbrown/shantytown/commit/85b55984d0a8453d83b3341ebce67928fc317124))
* refuse dispatch when host configuration is unreadable ([dbc9b8c](https://github.com/scbrown/shantytown/commit/dbc9b8cef5e6f92b6c5ad0c6b8d16b801fd4e296))
* refuse message delivery into Codex task lists ([e618a7a](https://github.com/scbrown/shantytown/commit/e618a7ac23a9b08004927f6d011ca4c4de2a73f3))
* refuse timed-out cycle fetches without changing agent state ([0c68597](https://github.com/scbrown/shantytown/commit/0c68597ef3a5859e7edc505591b194a52935855c))
* reject sample FIFOs without blocking stop delivery ([3c10edd](https://github.com/scbrown/shantytown/commit/3c10edd04420f3f850759f4731c8dce42965a8e4))
* report busy marker from the triage chrome window ([f7becac](https://github.com/scbrown/shantytown/commit/f7becac9ab243cb9948d1bc56be224b7ccbc5caa))
* report owned test fixtures outside fleet scrub coverage ([#195](https://github.com/scbrown/shantytown/issues/195)) ([5698c10](https://github.com/scbrown/shantytown/commit/5698c10fe43bdef206dae65bf82597edc4f8fc71))
* request expanded IRIs for crew projections ([3c0bb2c](https://github.com/scbrown/shantytown/commit/3c0bb2c5ef4c529f1d929d4da3d6b2daed385190))
* require host identity before routing a placed executive ([77e0bab](https://github.com/scbrown/shantytown/commit/77e0babbd458dea0a48f01629cc8ef72661e46ca))
* resolve off-host inbox recipients and register graph workers ([5cb9a48](https://github.com/scbrown/shantytown/commit/5cb9a48acdc74b94697389dfb7824e9aa1904c21))
* **roles:** a DECLARED role outranks the shape, and st crew renders the stack (aegis-nyce0l) ([8e59113](https://github.com/scbrown/shantytown/commit/8e5911388d4ff506b8cbb567fec1c6bec16245a4))
* **roles:** a DECLARED role outranks the shape, and st crew renders the stack (aegis-nyce0l) ([5717525](https://github.com/scbrown/shantytown/commit/5717525384a36291fd6a2d1cf3273b6ddf47d607))
* **roles:** a DECLARED role outranks the shape, and st crew renders the stack (aegis-nyce0l) ([041a1a8](https://github.com/scbrown/shantytown/commit/041a1a88152ea0603ab8c001129b78b105fec0c1))
* **roles:** emit declared keeper hooks and preserve haul continuation ([#199](https://github.com/scbrown/shantytown/issues/199)) ([4ba0a14](https://github.com/scbrown/shantytown/commit/4ba0a14c482737159a04d308678c783a7b1e1a51))
* route dispatch through the recipient host and shared board ([6a19089](https://github.com/scbrown/shantytown/commit/6a1908987f0f29c048ea8dae361d9c5904eeb52d))
* scope public artifact scrub exception to its pinned record ([7f13b81](https://github.com/scbrown/shantytown/commit/7f13b81b225a203b2da8c1479dd18e1d1b025c04))
* **scrub-guard:** a commit already on the PUSH REMOTE is not one this push introduces ([07f6e83](https://github.com/scbrown/shantytown/commit/07f6e834572cff0b850dacc857a1311828499dfa))
* **scrub-guard:** a scoped --root run never overwrites the fleet coverage gauge ([d2039d9](https://github.com/scbrown/shantytown/commit/d2039d9dbbb4cf1fe1a514f625fd294be469a1f3))
* **scrub-guard:** a scoped --root run never overwrites the fleet coverage gauge (aegis-27ka8g) ([25104c3](https://github.com/scbrown/shantytown/commit/25104c36b06ef90685a76a131cf3d42583ead61e))
* **scrub-guard:** exclude the bobbin calibration scratch snapshot, a transient copy never pushed from ([#139](https://github.com/scbrown/shantytown/issues/139)) ([c240726](https://github.com/scbrown/shantytown/commit/c2407263478e961ad473745dbf41f3c60caf00e0))
* **scrub-guard:** publish coverage into a writable FILE inside a read-only dir ([1faf0d7](https://github.com/scbrown/shantytown/commit/1faf0d7e40818edcb712f732df8504d73ce12d0f))
* **scrub-guard:** sandbox LIVE_GITLEAKS in --selftest too (aegis-0mhzqo) ([8c16631](https://github.com/scbrown/shantytown/commit/8c166310ea572c4345a18e08c357a22262ba0a7e))
* **scrub-guard:** sweep $HOME at any depth, and publish a coverage denominator ([0a69a92](https://github.com/scbrown/shantytown/commit/0a69a92ce21971a559463bb681664258780ca407))
* **scrub-guard:** sweep every root, not just the one beside this script (aegis-v7joru) ([1d4f7a1](https://github.com/scbrown/shantytown/commit/1d4f7a11ace56873cede53e8128fa695584322b5))
* **scrub-guard:** sweep every root, not just the one beside this script (aegis-v7joru) ([a8c3bed](https://github.com/scbrown/shantytown/commit/a8c3bedc40404e142477edaadb84f4ee0e9cbd9f))
* **scrub-guard:** validate the config at PUSH time, not only in --selftest (aegis-o4a3k) ([fd52a59](https://github.com/scbrown/shantytown/commit/fd52a59ca38481553bfff796f8c0046fa6969618))
* select a shared admission authority explicitly ([c03ba6e](https://github.com/scbrown/shantytown/commit/c03ba6e9e6030c34d5d1048fbb37ac65d0cac071))
* **settings:** a carried env key the deployment stops asking for must be REMOVED (aegis-936dop) ([61b3dac](https://github.com/scbrown/shantytown/commit/61b3dac63e80756c406b439923aca1668128d732))
* **settings:** write emitted role settings atomically; say when a re-render failed (aegis-yb8ifi) ([#125](https://github.com/scbrown/shantytown/issues/125)) ([724f91d](https://github.com/scbrown/shantytown/commit/724f91d69205cd2c81976ddb5b8e8dd94c9e0473))
* show full deferral instants in lapse reports ([#178](https://github.com/scbrown/shantytown/issues/178)) ([4fdf5b7](https://github.com/scbrown/shantytown/commit/4fdf5b7f4ae1faf92b1cd5652c72d92f385b647f))
* show session summary in post-cycle prompt ([#201](https://github.com/scbrown/shantytown/issues/201)) ([57092b9](https://github.com/scbrown/shantytown/commit/57092b9918437ad9278d83b71ce74e8cc4c99647))
* **st new:** the failed-launch line named the wrong layer and withheld the retry ([7ccf1cb](https://github.com/scbrown/shantytown/commit/7ccf1cb2f35a539ff5e44915ce5d0e2c7d2b88e1))
* **staleness:** the AHEAD count is unmeasured too when the fetch failed ([82a4716](https://github.com/scbrown/shantytown/commit/82a47163998c51c12aa181466e45fa3cec845472))
* **startup:** initiate administrator work and flag stale plate items ([#174](https://github.com/scbrown/shantytown/issues/174)) ([f452201](https://github.com/scbrown/shantytown/commit/f4522019392b4f559b80df30dab7ac2edbbb8b9f))
* **stats:** fail open on capture argument errors ([6c32034](https://github.com/scbrown/shantytown/commit/6c32034609c1ba718ba8f207bb84ec0ddb01f7af))
* **stats:** fail open on capture argument errors ([de85806](https://github.com/scbrown/shantytown/commit/de858061f9082003b663a2df5f7c65750de6fd52))
* **stats:** retain unknown native outcomes with transcript correlation ([#194](https://github.com/scbrown/shantytown/issues/194)) ([4b3ae5e](https://github.com/scbrown/shantytown/commit/4b3ae5ef5f745af7a5c0f72301b2b32f4ad95296))
* **stop_event:** re-probe a cannot-read before believing it (aegis-jms5s8 item 2) ([712dd83](https://github.com/scbrown/shantytown/commit/712dd838c8772b654ca9061cf99fa85cfe7a7af4))
* **stop:** preserve unknown plate reads in workflow advice ([#192](https://github.com/scbrown/shantytown/issues/192)) ([8a47bdc](https://github.com/scbrown/shantytown/commit/8a47bdc2d62c1ee8544f698b432d36af3e74a16f))
* **stop:** reap codex remote-control siblings (aegis-z50a0z) ([d3ce061](https://github.com/scbrown/shantytown/commit/d3ce061647d4498c0cc4ef691b9f32733226f9fc))
* **stop:** reap owned Codex code-mode helpers ([#181](https://github.com/scbrown/shantytown/issues/181)) ([0e85469](https://github.com/scbrown/shantytown/commit/0e85469b89f10d6d9e21ada2fe7aece46078cc60))
* suppress refused Quipu writes and contain startup-inbox tests ([#164](https://github.com/scbrown/shantytown/issues/164)) ([cfdab01](https://github.com/scbrown/shantytown/commit/cfdab01aa0e4ac8c761f4bd5dfff3194b628a274))
* **tend:** batch initial closed-condition reads ([#222](https://github.com/scbrown/shantytown/issues/222)) ([49ce946](https://github.com/scbrown/shantytown/commit/49ce946b2923a000756623f429158b3536573ecd))
* **tend:** fleet-wide sweeps run on the fleet owner host only ([#141](https://github.com/scbrown/shantytown/issues/141)) ([18287ab](https://github.com/scbrown/shantytown/commit/18287abdee62f84c41d19bffb9a7eb3fb3473fe0))
* **tend:** inject the codex-daemon probe, so a constructed test stops reading the host ([adb8e32](https://github.com/scbrown/shantytown/commit/adb8e32eaa74ef6ad00fe7831dbdb52c97d9c6da))
* **tend:** project deferred evaluation fields without hydration ([#224](https://github.com/scbrown/shantytown/issues/224)) ([581c624](https://github.com/scbrown/shantytown/commit/581c624c6ba9d637fb4b04898acdd165b190d781))
* **tend:** read exact status for closed conditions ([#220](https://github.com/scbrown/shantytown/issues/220)) ([a69a19e](https://github.com/scbrown/shantytown/commit/a69a19e45417e4388dce11766c96e098ff36cc76))
* **tend:** the blocked-by topic tag is not a hold (aegis-sfpfwf) ([#130](https://github.com/scbrown/shantytown/issues/130)) ([a2fe8c8](https://github.com/scbrown/shantytown/commit/a2fe8c859e235831355ae9d3610bfcf6a54cf2bf))
* **tend:** warn when a firings query reaches half the row cap, before the reaction stops at it ([#138](https://github.com/scbrown/shantytown/issues/138)) ([c952465](https://github.com/scbrown/shantytown/commit/c952465bfb240d5e024380eb250aaf6d47a3cc27))
* **test:** my stdout-contract test asserted a fact about the host it ran on ([9187e28](https://github.com/scbrown/shantytown/commit/9187e28047080381dd9eb5a91d6148bcf5493a69))
* **test:** the deferral test's "future" date arrived (aegis-x8q92n) ([f76c302](https://github.com/scbrown/shantytown/commit/f76c3025c51ae688074d760dd72de556e718f3d7))
* **test:** the window race test ate the exception it was failing on ([e630da5](https://github.com/scbrown/shantytown/commit/e630da55736e09c6a8c85f5217eb95e065747427))
* **tier:** a non-router tree role is wired under the administrator; test --create --lead by trait ([#150](https://github.com/scbrown/shantytown/issues/150)) ([4aca330](https://github.com/scbrown/shantytown/commit/4aca330280733fae8e94ade95faee2a5c23f15e1))
* **tooling:** retiring a skill refused to launch every live workspace (aegis-adttz8) ([fcd7dfb](https://github.com/scbrown/shantytown/commit/fcd7dfbd0792bd32283023180ec03a01d7df24c4))
* **tracker:** route deployed beads backend through br (aegis-ywrnd) ([aa9dff4](https://github.com/scbrown/shantytown/commit/aa9dff439124e1fb47cbd0a3eb929a76f649ff4b))
* **tracker:** route deployed beads backend through br (aegis-ywrnd) ([65f0db8](https://github.com/scbrown/shantytown/commit/65f0db88d3b609a92795aae64c1736355afb9b06))
* use native Codex terminal counts at automatic cycle boundaries ([#219](https://github.com/scbrown/shantytown/issues/219)) ([76f7cf8](https://github.com/scbrown/shantytown/commit/76f7cf82544866cddc763dfd57040f0960f532db))
* **window:** a loser that arrives mid-create is REFUSED, not told the ledger is corrupt ([b54f060](https://github.com/scbrown/shantytown/commit/b54f06064c3d5be0d3565dec04bf1572feaf8c63))
* **work-item:** preserve typed wire identity in scoped show reads ([#226](https://github.com/scbrown/shantytown/issues/226)) ([459ecd0](https://github.com/scbrown/shantytown/commit/459ecd0bf213ec787401f1752a864e4fda822df6))
* **worktree:** require explicit unrelated branch resume ([#207](https://github.com/scbrown/shantytown/issues/207)) ([57db9e4](https://github.com/scbrown/shantytown/commit/57db9e4005b04a22502906cb780af28f60dab7ae))


### Performance Improvements

* project remote tracker fields without issue hydration ([#213](https://github.com/scbrown/shantytown/issues/213)) ([0a5cd6a](https://github.com/scbrown/shantytown/commit/0a5cd6ac5083c8b86c1622b21d04375501e304c4))
* scope administrator stop gate reads ([#215](https://github.com/scbrown/shantytown/issues/215)) ([c56b055](https://github.com/scbrown/shantytown/commit/c56b0558168c7b952599c3368662e47b284b1661))
* scope supervisor tracker reads and declare caller identity ([#218](https://github.com/scbrown/shantytown/issues/218)) ([fa8543e](https://github.com/scbrown/shantytown/commit/fa8543eb96f48c1b613e19b75b9e3e8eb4a3e97c))
* **tend:** unblocked-event firings read as single-pattern queries, joined in st (aegis-mrv3tt) ([#137](https://github.com/scbrown/shantytown/issues/137)) ([5582c3a](https://github.com/scbrown/shantytown/commit/5582c3a773178d10cef1bfbe070fa11826cb0546))


### Documentation

* add CONTRIBUTING.md ([52a708a](https://github.com/scbrown/shantytown/commit/52a708a837a813e6f67c7c0c78a7f096ef4cb6d7))
* add CONTRIBUTING.md ([70173fb](https://github.com/scbrown/shantytown/commit/70173fb27bde792788b5ef34d2063e5588c0f556))
* fix five README/docs statements the code contradicts, and pin the README prose count ([a8a043e](https://github.com/scbrown/shantytown/commit/a8a043e7b533474a7c3b9c506f8cc4ffbfad585e))
* **harnesses:** link codex.py by GitHub URL, not a path outside the book (aegis-6281x6) ([#151](https://github.com/scbrown/shantytown/issues/151)) ([fa9f9a0](https://github.com/scbrown/shantytown/commit/fa9f9a07c2390a6349eb89a3f2680467b52c682a))
* **help:** show seeds recipes alongside br backend recipes ([#165](https://github.com/scbrown/shantytown/issues/165)) ([569d952](https://github.com/scbrown/shantytown/commit/569d9521739d320653fd17aaaae887ed6571f4da))
* **history:** say why the source pruner is timed and the archive one is not ([0bccf05](https://github.com/scbrown/shantytown/commit/0bccf05cca58e67fdb5bf2f12e90a7e6c527088a))
* include linked operating guides in the book ([#156](https://github.com/scbrown/shantytown/issues/156)) ([89d737c](https://github.com/scbrown/shantytown/commit/89d737cfadefdc76fb182c3dfc7b2867ab45d5dc))
* list private stop sample configuration ([0047ec0](https://github.com/scbrown/shantytown/commit/0047ec0c82b9d49b862708f96758790a0ef7eafa))
* make second-host examples pass command and path guards ([a8305ea](https://github.com/scbrown/shantytown/commit/a8305ea49f3ff1f338670762fe4d4b544cf25098))
* neutral example host names in configuration and jobs ([#152](https://github.com/scbrown/shantytown/issues/152)) ([01365e4](https://github.com/scbrown/shantytown/commit/01365e43fa2baf5a2994db34ea912a51c7baf91f))
* placeholder peer root that the identifier ratchet accepts ([6e75943](https://github.com/scbrown/shantytown/commit/6e75943d301fb24baa8da626238432517f8a0b34))
* README cut to a pitch, the rest becomes an mdbook published to Pages ([fe3916b](https://github.com/scbrown/shantytown/commit/fe3916b2a121cd17fd73608f1e48c50984fd799c))
* **readme:** one logo, current counts, and the features that landed since the pitch was written ([d73b98f](https://github.com/scbrown/shantytown/commit/d73b98f16598c6ee49e73366c955989c061d3cdc))
* repair current book chapters and section links ([#212](https://github.com/scbrown/shantytown/issues/212)) ([03e59c2](https://github.com/scbrown/shantytown/commit/03e59c2972321fd87713b841752369a54d39267b))
* the book — README cut to a pitch, everything else into an mdbook ([221b99e](https://github.com/scbrown/shantytown/commit/221b99e28bf6a585842fb285f9c8149363648f3f))
