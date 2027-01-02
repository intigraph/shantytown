# Release checksums

Shantytown publishes a Python wheel and source archive. After the existing test
and build gates, the release workflow creates `SHA256SUMS` for that exact pair,
then verifies it before the installed-wheel console proof and again before upload.

The producer requires exactly one pure-Python Shantytown wheel and one source
archive. Package names, versions and filenames must agree. Missing or duplicate
artifacts, symlinks, extra files and existing manifests refuse publication.

Download the wheel, source archive and checksum asset from the selected release
and verify their bytes before installation:

```sh
sha256sum -c SHA256SUMS
```

The manifest contains exactly one wheel entry. Automated consumers should also
compare that digest with their independently reviewed pin; agreement with a
checksum downloaded alongside an artifact is not independent source review.
An older release may need a separately reviewed checksum sidecar for its existing
assets. Adding that sidecar does not rebuild or replace its wheel or change its
version.

## Restart a release that stopped before publication

The release job runs the whole test suite with the same parallel command as CI,
then builds and publishes. If the job is cancelled or fails before the
publication step, for example at its 40-minute limit, the version is tagged but
its GitHub release stays a draft without files. Nothing was published.

First confirm that state. The answer must be `true` with `0` files:

```sh
gh release view <tag> --json isDraft,assets --jq '.isDraft, (.assets | length)'
```

Then restart only the failed jobs of that same run:

```sh
gh run rerun <run-id> --failed
```

A job that reached its time limit is shown as cancelled and is included. The
finished `release-please` job is not run again, so its recorded tag and commit
reach the release job unchanged, and every gate runs again before publication.

**Do not rerun the whole run.** Release Please would run again, find the release
it already created and report no new one. The release job is then skipped, the
run looks finished and the draft remains.

A rerun uses the workflow and source of the original commit. A later fix to
`release.yml` or to a test does not reach it: if the same cause would stop it
again, the fix needs a new release.

If the release already has files or is no longer a draft, the job stopped during
or after publication. Do not restart it blindly: publication refuses files that
exist and a release that is already published. Compare the files with
`SHA256SUMS` first, and see [PyPI publishing](pypi-publishing.md) for the upload
that follows.
