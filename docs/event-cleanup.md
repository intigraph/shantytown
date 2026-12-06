# Lifecycle cleanup

A successful crew cycle and an ephemeral completion invoke cleanup for that
agent's declared worktrees. There is no cleanup timer. Primary crew checkouts
are retained. A linked worktree is removed through Git only after a successful
fetch, remote reachability of HEAD, an empty stash and status containing only
ignored paths. Locked, dirty, unpushed, untracked or in-use work is retained.
Git state is checked again immediately before removal. Branch refs are retained.

Wholly ignored `target`, `node_modules`, `.venv`, `__pycache__`, `dist` and `build`
directories are independently reclaimable, including within a dirty worktree.
Tracked files, symlink escapes and nested filesystems are refused. An allocation
measurement refusal retains that path and logs the error with zero reclaimed
bytes; cleanup continues with the other independently admitted paths. Open file
descriptors and process working directories are checked twice for processes
owned by the cleanup executor's uid, which also owns the crew/job processes.
Foreign-owned PID entries are skipped before reading cwd or file descriptors.
Unreadable ownership retains storage. Zombies (State Z) have no open files and
are skipped. The executor's systemd user manager is exempt only when its PID
matches `user@$UID.service` MainPID, its comm is `systemd`, its parent PID is 1,
and its UID equals the executor's. Its `sd-pam` child is also exempt, with the
parent identity verified. Executable-based exemptions are exactly
`/usr/bin/ssh-agent` and executables under `~/.local/share/Steam`; names alone
do not establish either identity.

For another unreadable owned process, executable identity determines whether it
blocks cleanup: `git`, `codex`, `claude`, `node`, `python` (including versioned
interpreters), `cargo`, `rustc`, `sd` and `st` retain UNKNOWN/KEEP. A readable
executable outside those crew tools does not block. An owned PID whose executable
cannot be identified also does not block: lack of identity is not evidence of crew
activity. Unreadable ownership still retains storage. A known live cwd or open descriptor always establishes
use before this fallback, and keeps the target.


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
