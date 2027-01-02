# Protected job controller artifact

A protected job has two halves. The root half is the fixed launcher
([ephemeral agents](ephemeral-agents.md)). The unprivileged half is the controller:
the dedicated account that selects, launches, polls and stops jobs through `st`.
`scripts/st-job-controller` is the entrypoint for that account on Linux. It is a
single file that starts `shantytown.cli:main` from the immutable private runtime
and from nowhere else.

`scripts/job-controller.py` builds and verifies it offline. Neither command
installs, signs, uploads or runs anything, and neither makes an account or a host
ready. No release publishes this artifact today.

## What it is bound to

The first line is fixed:

```text
#!/opt/shantytown-job-launcher/bin/python3 -BIS
```

The build fills in one line of the source, `BINDING`, with the full Shantytown
commit, the SHA-256 of the runtime's `manifest.json`, the platform and the
architecture. The source file itself is unbound and refuses to start.

## The runtime it expects

The runtime comes from Tambo's job runtime builder. This build reads a directory with:

- `manifest.json`: exactly `version` (1), `platform` (`linux`) and `files`, a map
  from relative name to SHA-256. It names every other file, and nothing else is
  in the directory. Links and special files refuse. So do more than 4096 files,
  the limit of the installer, which does not count the manifest itself.
- `launcher`: the bytes of `scripts/st-job-launcher` at the same Shantytown commit.
- `runtime/app/shantytown/`: every tracked file of the package at that commit,
  unchanged, and nothing else under `runtime/app/`.
- `runtime/bin/python3`: a native ELF executable for the chosen architecture, not
  a link or a script.
- `runtime/lib/python3.N/`: one standard library, 3.11 or newer, with `os.py`
  and `encodings/__init__.py`.

The installer puts `runtime/` at `/opt/shantytown-job-launcher`, keeps the
manifest bytes there as `.artifact.json`, and installs the launcher at
`/usr/local/libexec/st-job-launcher`. The controller reads those three places.

The runtime may leave out `cryptography`. `st` starts without it, and a job with no
signed run ends normally, but the features that verify signatures do not work. A job
that must have a signed run gets none and never borrows another key. If such a run
exists already, teardown records that it could not destroy the run's capability,
keeps the capability file and does not mark it destroyed. A controller that needs them needs a
runtime that ships it in the standard library directory, because `-S` keeps
`site-packages` off the import path.

This build does not check that the standard library or the shared libraries are
complete. That is for the runtime builder's own verification. If a module is
missing, the controller refuses to start.

## Build

```sh
python3 scripts/job-controller.py build \
  --source-commit "$COMMIT" --runtime "$RUNTIME" \
  --runtime-manifest-sha256 "$RUNTIME_SHA256" \
  --architecture x86_64 --output "$OUT"
```

The source is read from the commit's git objects, so uncommitted edits, replace
refs and git configuration do not reach the result. `$OUT` must not exist. It
receives `controller` and `controller.statement.json`. The same commit, runtime
manifest and architecture give the same bytes: no time, path, user or host is
recorded.

The build prints `observed_controller_sha256`. **Do not use it as the pin for the
same build.** That would only prove the file equals itself.

## Verify

```sh
python3 scripts/job-controller.py verify \
  --source-commit "$COMMIT" --runtime "$RUNTIME" \
  --runtime-manifest-sha256 "$RUNTIME_SHA256" \
  --architecture x86_64 --artifact "$OUT" --controller-sha256 "$CONTROLLER_SHA256"
```

Verification compares the file with the supplied digest, checks the runtime
again, rebuilds the controller and the statement from the commit, and requires
equal bytes. It reports `signature` and `installed` as `NOT CHECKED`, because it
looks at neither.

## What the controller refuses when it starts

All of this happens before it imports any application code, except the last row.

| Gate | Refuses |
|---|---|
| Interpreter | Anything but the private `bin/python3` with `-I`, `-S` and `-B`; an import path outside the private runtime |
| Account | Root, any UID below 10000, a process with mixed real, effective or saved IDs |
| Installation | A path that is not owned by root, or that others can write |
| Runtime | Another manifest digest or architecture; a missing, extra, linked or altered file; another launcher |
| Identity and catalog | No protected identity policy for this UID; a job's principal; a job catalog that is invalid or names another controller |

`st` treats a missing identity policy as a host that has not migrated, and then
uses the agent name from the environment. The controller has no such fallback.
It also replaces inherited `PYTHON*` settings, so helpers that `st` starts with
the same interpreter load the pinned application and not the current directory.
A helper that `st` starts with `-I` ignores those settings. Its command names the
application directory instead, which comes last on the import path, so neither the
current directory nor the environment can supply the module.

The controller adds these gates in front of `st`. It replaces none: the launcher
still checks the catalog, the digest and the caller's UID for every operation,
and `st` still authenticates its actor.

## Signed provenance, for a later delivery

Not implemented here. A release needs these steps, each in its own review.

1. **Build in the release workflow**, from a protected tag, with a runtime
   manifest digest that was reviewed beforehand.
2. **Sign the statement.** `controller.statement.json` is an unsigned
   [in-toto Statement v1](https://in-toto.io/Statement/v1). Its subject is the
   controller's SHA-256 and its predicate repeats the binding. The publisher
   signs it with the workflow's identity. The signature must cover the statement's
   exact bytes and name the repository, the workflow and the commit.
3. **Rebuild independently.** Someone other than the publisher runs `build` on
   another machine from the same commit and the same runtime, and records the
   observed digest.
4. **Compare three values**: the subject digest in the signed statement, the
   independent rebuild's digest, and the digest of the downloaded file. The
   reviewed pin is that value only when all three are equal. Check the signer's
   identity against the expected repository and workflow, not only that a
   signature exists.
5. **Verify with that pin**, then hand over the file, the pin, the signed
   statement and the verification output together.

A digest that only the builder reported, a fixture, or a statement without a
checked signer does not qualify an artifact. The offline tests use this
repository's own application beside an inert ELF header. They prove the
refusals and the reproducible bytes, not that a native runtime works.
