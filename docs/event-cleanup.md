# Lifecycle cleanup

A successful crew cycle and an ephemeral completion invoke cleanup for that
agent's declared worktrees. There is no cleanup timer. Primary crew checkouts
are retained. A linked worktree is removed through Git only after a successful
fetch, remote reachability of HEAD, an empty stash and status containing only
ignored paths. Locked, dirty, unpushed, untracked or in-use work is retained.
Git state is checked again immediately before removal. Branch refs are retained.

Wholly ignored `target`, `node_modules`, `.venv`, `__pycache__`, `dist` and `build`
directories are independently reclaimable, including within a dirty worktree.
Tracked files, symlink escapes and nested filesystems are refused. Open file
descriptors and process working directories are checked twice for processes
owned by the cleanup executor's uid, which also owns the crew/job processes.
Foreign-owned PID entries are skipped before reading cwd or file descriptors.
Unreadable ownership or incomplete visibility into an owned process is UNKNOWN
and retains storage; restricted foreign processes do not block reclamation.
The sole owned-process exemption is the per-user systemd manager: its PID must
match the system manager's `user@$UID.service` MainPID, its comm must be
`systemd`, its parent PID must be 1, and its UID must equal the executor's. An
unavailable lookup or incomplete identity never exempts an unreadable process.

Optional `cleanup.json` in the st state root declares exact external Cargo
paths and explicit keep paths per agent. No shared build directory is scanned
to infer ownership. For example (all paths must be absolute):

```json
{"version":1,"owners":{"worker":{"targets":[
  {"path":"/tmp/example-cache/old","repo":"/tmp/example-repo"},
  {"path":"/tmp/example-cache/new","repo":"/tmp/example-repo"}
],"keep":["/tmp/example-repo-wt/worker"]}}}
```

External targets require a real repository and a non-symlink `CACHEDIR.TAG`.
The newest known target per common Git repository is kept warm by default;
keeping a target also retains its containing worktree. Keep paths protect both
ancestors and descendants. Do not register paths owned by another agent.

Per-path dispositions (including allocated bytes removed) are appended to
`cleanup/events.jsonl` under the state root. Counter totals persist in
`cleanup/bytes.json`; the governor publisher exports
`st_cleanup_bytes_freed_total{trigger="cycle|ephemeral"}`. Corrupt counters remain
UNKNOWN rather than publishing an invented zero. Failed proof or cleanup does
not prevent the lifecycle transition. No cleanup branch deletes source refs.
