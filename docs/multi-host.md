# A crew across hosts

One crew can run on more than one machine. Each host has its own store, its
own panes and its own timer, and launches only the agents placed on it. The
hosts name each other as peers, and a command for an agent on another host
runs that host's own `st` over SSH.

![One crew on two hosts. Each host has its own store, panes and timer running st fleet tend. The hosts declare each other as peers and reach each other over SSH, which carries st go, st inbox and the st crew census. Both hosts read the same Quipu registry of members and the same board of work items. st ops doctor --deploy and --relay check the setup from both directions.](diagrams/two-hosts.svg)

## What is shared and what stays local

| | where it lives |
|---|---|
| Members, roles and the host each member runs on | the Quipu registry, read by every host |
| Work items and their owners | one tracker, declared in every host's `shantytown.toml` |
| Cards, settings and `shantytown.toml` | each host's own store |
| Panes and agent sessions | the host the member is placed on |
| The timer that runs `st fleet tend` | each host, for its own agents |

## Set it up

Do these in order. Each step links to the page with the full commands.

1. **Install the same `st` on each host.** Check with `st --version`.
   See the [installation reference](installation-reference.md).
2. **Scaffold each host with a distinct name and the other host as a peer.**

   ```sh
   st --root /opt/second/store fleet init -y \
     --host second --admin second-admin --crew second-worker \
     --peer first=operator@first.example,/opt/first/store \
     --quipu-server https://graph.example \
     --ontology-namespace https://fleet.example/ontology/
   ```

   A host that already has a configuration gets a `[host.peers.<name>]` table
   added by hand. See [New-host setup](new-host.md#scaffold-each-host).
3. **Register each host and place each member in the registry.**
   See [Register the Host identity](new-host.md#register-the-host-identity).
4. **Project the cards.** Preview first, then write:

   ```sh
   st --root /opt/second/store fleet roles sync --require-host-sync 1 --dry-run
   st --root /opt/second/store fleet roles sync --require-host-sync 1
   ```

   The preview lists this host's members and names the ones it skips. See
   [Place members and inspect projection](second-host.md#place-members-and-inspect-projection).
5. **Point every host at one board.**
   See [Use one board on every host](second-host.md#use-one-board-on-every-host).
6. **Prove it from both hosts.** Run each check over non-interactive SSH, in
   both directions:

   ```sh
   ssh -o BatchMode=yes operator@first.example \
     'st --root /opt/first/store ops doctor --deploy'
   ssh -o BatchMode=yes operator@first.example \
     'st --root /opt/first/store ops doctor --relay'
   ```

   Then send one durable message to an agent on the other host and read it
   there. See [Prove messaging across the boundary](second-host.md#prove-messaging-across-the-boundary).

## What crosses the boundary

| command | across hosts |
|---|---|
| `st go ITEM AGENT` | finds the agent's host and runs `st go` there. The receiving host does its own admission, pane check and tracker read-back. |
| `st inbox AGENT MESSAGE` | relays through the declared peer. Add `-d` when the message must survive. |
| `st crew` | reads each peer and shows its agents with a `HOST` column. See [Fleet view across hosts](cli-crew.md#fleet-view-across-hosts). |
| `st crew --governor` | uses account observations from every host. See [Account governors across hosts](cli-supervision.md#account-governors-across-hosts). |
| `st fleet tend` | supervises local agents only. With `[host] admission_owner` set, launches serialize on one host while it is up. |

For ephemeral tasks, follow the [crew charter for cross-host task requests](roles.md#crew-charter-for-cross-host-task-requests).
Only the target host's authorized crew may queue the task.

## Limits

- A host that cannot be reached is reported as unknown. It is never treated as
  an empty crew.
- An SSH failure or timeout during `st go` means delivery is unconfirmed.
  Inspect the destination and the board before you retry.
- A cross-host `st go --repo` is refused, because a local store path has no
  meaning on another host.
- A durable inbox on the `files` backend persists on the receiving host only.
  Use a shared board when a message must be visible fleet-wide.

## Moving a member to another host

`st` has no command that moves a member. `tests/test_crew_continuity.py` checks
the parts a move depends on, with two isolated stores and an empty target
workspace. Run it with `python3 -m pytest -q tests/test_crew_continuity.py`.

| | on the target, with the source host gone |
|---|---|
| Name, role, lead and host | projected from the registry by `st fleet roles sync` |
| Tools and instructions | rendered from the tooling manifest by `st ops provision` |
| Current item | read from the shared board by `st anchor` |
| Handoff | read from the item's comments, if the member posted one |
| Harness, model and workspace path | not in the registry; set them on the target's card |
| Pending resume brief, transcripts, scratch files and unpushed commits | stay on the source host |

Before you move a live member, account for these gaps:

- **Nothing fences the old host.** There is no lease with a takeover counter. A
  host that reads the registry refuses a member placed elsewhere, but its own
  card still passes, and `st fleet roles sync` leaves that card in place. Stop
  and retire the member on the source first.
- **The target's startup text names the item, not the handoff.** Read the item's
  comments before acting on it, because a hold may be recorded only there.
- **The target cannot date a handoff.** The launch stamp is local to the source,
  so the checkpoint check on the target reports unknown until the first launch.
- **The test covers one machine.** It does not exercise SSH, credentials, a live
  harness or a second operating system.

## Single-job offload peer

Use a dedicated Linux or WSL2 store with systemd user services, cgroup v2,
and a tmux build that creates a private `tmux-spawn-*.scope` per pane. Complete
the host identity, account, tracker, peer census and admission setup above
first. Use the same work tracker as the controller. Keep the pool disabled
until the heartbeat producer and the scope freezer have been verified.

On the controller add a peer, substituting the registered host name and
the SSH alias that reaches the Linux environment.

```toml
[host.peers.spare]
ssh = "worker@spare.example"
root = "/opt/crew/store"
```

On the offload peer merge these settings into its configuration.

```toml
[host]
name = "spare"
admission_owner = "controller"

[host.peers.controller]
ssh = "worker@controller.example"
root = "/opt/crew/store"

[ephemeral]
max_agents = 1
recruit = false
foreground_signal = "/run/crew/foreground.json"
```

A trusted host adapter must atomically replace a small local JSON file at
least every five seconds. Use a directory outside job write access. Send
only these aggregate booleans, with no user identities, window titles or
browser data.

```json
{"signed_in":true,"gaming":false,"heavy_video":false}
```

Set `gaming` for active play and `heavy_video` for foreground heavy video.
An idle game launcher alone leaves both false. A signed-in user with either
activity holds new requests in the ordinary queue. After the foreground
clears, use the usual authorized `st agent spawn --drain` if no job end
triggers a drain. A missing, malformed, future-dated or 15-second-old
signal also counts as busy. The job shell starts at nice 10 or lower priority.
An independent user service checks every five seconds and freezes the job's
private scope, including descendants. It thaws on fresh idle evidence. The
poll and three-second control timeout fit the 30-second yield target even on
heartbeat loss. The job keeps its slot and normal lifetime limits while
frozen. Failure to establish exclusive scope, priority, freezer or watcher
readiness blocks runtime start.

Use the peer's regular authorized spawn command over SSH. Optional Wake-on-LAN
belongs to the host operator. Wait for a fresh idle heartbeat after wake.
For example, from the controller with an authorized account on the peer,

```sh
ssh worker@spare.example 'st --root /opt/crew/store agent spawn --ephemeral --job task --repo owner/project --item task-1'
```

The peer's own governor and identity checks still apply. Its standard job
ledger and report path deliver the result to the shared item. Inspect that
item and the peer ledger before retrying an uncertain SSH response. To
withdraw the peer, drain the pool and let the running job finish before
disabling launches and removing the peer entries.

### Replaying a lost claim offline

Run `python3 -m pytest -q tests/test_peer_recovery.py` to simulate a
controller and isolated peer stores. If the forwarding process dies before
the controller records a launch, the queue recovers the ticket once. Each
claim has a fresh ID. A resumed drain cannot reserve or discard a ticket
that another drain has reclaimed.

The simulation delivers signed reports in both orders and checks that only
the current claim settles the ticket. It also checks that a busy peer admits
no work. The transport and broker are test fixtures. A disconnect alone
does not establish that a remote job stopped. For manual SSH offload, keep
the ledger and shared-item checks above.
