# macOS protected job account

Unattended ephemeral jobs need their own Unix identity. This page ports the
Linux job-slot setup (the deployment's own Linux slot provisioning and
[Check the protected apply slot](ephemeral-agents.md#check-the-protected-apply-slot))
to macOS. It gives the operator three scripts in `scripts/macos/`: one sets the
account up, one checks it, one undoes it. The operator runs them with an admin
password. An agent never runs them, and none of them changes
`ephemeral.unattended_uid_ready`.

## What the Linux setup guarantees, and how macOS meets it

| Guarantee | Linux | macOS |
|---|---|---|
| A distinct UID for each slot | One account per slot from the role, UID ≥ 10000 | A hidden local user made with `dscl`, UID ≥ 10000 and taken from the root-owned manifest. The setup script refuses a UID or GID that another account already holds, and a UID with a consumed-launch receipt. |
| A private group | Same-name group, GID = UID | Same-name group with `PrimaryGroupID` = UID and no members. The account's primary group must not be `staff` (GID 20). Members of `staff` can enter every admin home that is `drwxr-x---`, which is the default on macOS. |
| No login shell | `/usr/sbin/nologin` | `UserShell /usr/bin/false`, `Password *` and `AuthenticationAuthority ;DisabledUser;`. The account cannot sign in at the login window, over SSH or with `su`. `IsHidden 1` keeps it off the login window. |
| A private home | 0700 home owned by the job | `/var/lib/shantytown/agents/<slot>` (the real path is under `/private/var`), mode 0700 and owned by UID:GID. The parent folders are root-owned and not writable by others. `NFSHomeDirectory` must equal the manifest's `home` exactly, because the launcher compares the two strings. |
| Fixed launcher operations only | A sudoers fragment that names only the helper | `/etc/sudoers.d/shantytown-job-launcher`. The controller account gets `prepare`, `check`, `launch`, `stop` and `poll`, and the job account gets only `submit`. Each rule names the exact principal and manifest digest, and sudo runs with `env_reset`. The helper `/usr/local/libexec/st-job-launcher` checks the inventory, the digest and `SUDO_UID` again on every call. |
| No copy of controller credentials | Jobs get only declared deliveries | The same rule applies (see below). The job cannot open the controller's login keychain: macOS keychains are per user, and the check script shows that the job cannot even list `~/Library/Keychains`. |
| Root-owned manifest and slot reservation | `/etc/shantytown/jobs` | `/Library/Application Support/Shantytown/jobs`: `slots.json`, one manifest for each principal, `account-receipts/` and `used/`. Every component of the path is owned by root and not writable by group or others. The scripts refuse otherwise. |

### Why dscl and not sysadminctl

`sysadminctl -addUser` makes a login user. It sets a password and can give
the user a secure token. This account must never sign in. The `dscl` steps
match `shantytown/job_accounts.py`, which the reviewed `resume-accounts`
operation uses, so the account the script makes is the one the launcher checks.

### How the harness signs in to Claude as the job user

The job never reads the controller's `~/.claude` or its keychain item. The
operator signs in once as themselves, runs `claude setup-token` to make a
separate long-lived token for jobs, and stores it in a file that only the
controller account can read. They then declare the file as a job delivery:

```toml
[[credentials]]
name = "CLAUDE_CODE_OAUTH_TOKEN"
source = "file:/path/only/the/controller/can/read"
deliver = "env"
to = ["jobs"]
```

The launcher reads the file with the controller's authority. It gives the
token to the job only after the UID drop. The token is never written into the
manifest, the card or the job record
([credential delivery](credentials.md)). `CLAUDE_CONFIG_DIR` comes from the
manifest's environment allowlist and points inside the job's private home.
The token can be revoked without touching the controller's own login.

### How the job reaches its repo checkout

The launcher requires the job's `workspace` to be owned by the job UID with
mode 0700. So the job cannot use a `git worktree` of the controller's clone,
because that worktree's `.git` lives in a folder the controller owns. The
workspace is a clone inside the job's home. The job fetches it from the forge
and pushes back with its own token, which is declared like the one above
(`SHANTY_FORGE_TOKEN_FILE`, `to = ["jobs"]`).

## Defects the check catches on an older slot

An account made before these scripts may still have these defects. The
launcher's native check refuses each of them, and the check script reports
each one as a FAIL:

- The primary group is `staff` (20) rather than the private GID. This lets
  the job user enter every admin home that is `drwxr-x---` and read the
  folders in it that are open to everyone, such as `~/.claude` and `~/.config`.
- `AuthenticationAuthority` has no `;DisabledUser;`.
- `NFSHomeDirectory` is spelled `/private/var/...` where the manifest says
  `/var/...`.
- The manifest is identity-only: it has no `argv`, `workspace` or `request`.
  The helper refuses every launch operation for such a slot, whatever sudo
  allows.

The controller UID in the manifest must be a dedicated account with a UID of
at least 10000. An operator's own login account (UID 501 on a typical Mac) is
below that floor and cannot be the protected controller. If `st` runs as the
operator's login account, the operator must decide something first: run the
job controller as the manifest's controller account with its own private
store, or provision a new controller account and catalog. The scripts do not
make that choice.

## The operator's step

```sh
cd <a shantytown checkout>
sudo sh scripts/macos/job-account-setup.sh PRINCIPAL
sudo sh scripts/macos/job-account-check.sh PRINCIPAL --target /path/to/a/token
```

The setup script reads the manifest and checks it against its catalog pin.
It then gives the account a private group and disables its sign-in, removes
it from every group that lists it as a member, and makes the home private.
It writes the sudo rule only when the manifest is a launch capability. For an
identity-only slot it says so and writes nothing. When a launch capability is
installed later (`python -m shantytown.job_manifest`, see
[job slots](job-slots.md)), run the script again so the rule pins the new
digest.

The check prints one PASS, FAIL or SKIP line per fact and exits 0 only when
nothing failed. Anything it cannot establish counts as a FAIL. It checks the
account attributes and the root-owned chain. It checks that the job user has
no admin rights, no direct group memberships, no group it cannot explain (see
[groups every local account is in](#groups-every-local-account-is-in)) and no
sudo rights beyond `submit`. Running
as the job user, it then tries to read or enter the operator's home and the
controller's home: `.ssh` and every key in it, `.claude`, `.claude.json`,
`.config` (including `shantytown`, `quipu` and `gh`), `.netrc`,
`.git-credentials`, `~/Library/Keychains`, and each `--target`. A positive
control first proves that the job user can write its own home. Without it,
each "denied" result could just mean the probe runner was broken.

### Groups every local account is in

`id -G` for a correctly isolated job user still lists more than its private
group. Every local account is in `everyone` (12) and `localaccounts` (61), and
macOS nests those two groups into others. Two show up on a typical Mac:

- `com.apple.sharepoint.group.N` (GID 701 or near it, named after a user's
  Public Folder): File Sharing makes one of these for each shared folder and
  nests `everyone` in it, so every account may reach that share.
- `_lpoperator` (GID 100, "Print Operator"): the printing system's operator
  group, which may manage print queues. It nests `localaccounts` (and
  `_lpadmin`).

The check tells two kinds of membership apart. A **direct** one is the job
user's name in a group's `GroupMembership` or its UUID in `GroupMembers`, in
any group. That is always a FAIL. An **implied** one is a group the user is in
only because the group nests `everyone` or `localaccounts`. The check prints
each implied group on a `NOTE` line with its name, GID, `RealName` and the
group it nests. It passes the group only if a second probe shows that no
protected path carries an ACL entry for it (`ls -lde`, by name or by UUID).
The read probes above already show that the group gives no read on those
paths. A group that is neither direct nor implied, a GID that no group record
names, and a record the check cannot read are FAILs.

To have no implied groups at all, remove the nesting instead:

- Stop sharing the Public Folder: in System Settings, General, Sharing, File
  Sharing, remove it from the shared folders, or turn File Sharing off. Run
  the check again and the sharepoint group should be gone from its output.
- `_lpoperator` nests `localaccounts` so that local users can manage print
  jobs. Removing that (`sudo dseditgroup -o edit -d localaccounts -t group
  _lpoperator`) changes printing for every local account, so it is the
  operator's decision, not the job account's.

Readiness stays false until the check passes. After that, the operator sets
`ephemeral.unattended_uid_ready = true` in the controller's configuration.
Nobody sets it for them. Then preview a spawn from the controller
(`st agent spawn --ephemeral --job task --item ID --repo OWNER/NAME -n`) and
expect the slot to match. A preview skips the privileged native check, so it
proves nothing about accounts or keys.

## Undo

```sh
sudo sh scripts/macos/job-account-undo.sh PRINCIPAL                  # remove the sudo rule
sudo sh scripts/macos/job-account-undo.sh PRINCIPAL --delete-account # and the account
```

Removing the sudo rule stops every launch through the helper. With
`--delete-account`, the script refuses while any process runs as the job UID.
It deletes the user and its group and moves the home to a root-owned folder
under `/var/lib/shantytown/retired/` for review. The catalog, manifest and
receipts stay, so the UID is never given to a new account. If you set
`unattended_uid_ready`, set it back to false yourself.
