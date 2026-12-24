# Running the test suite on a Mac

CI runs the suite on Linux, and that run decides whether a change can land. The
suite also runs on macOS, and there a complete run is useful as a second
opinion. It is only useful if a red result means something: a regression is
easy to miss among failures that happen on every Mac run.

## The command

```bash
mkdir -m 700 /private/tmp/st      # once; owned by you, mode 0700
export XDG_RUNTIME_DIR=/private/tmp/st
uv run --no-project --with-editable . --with '.[test]' python -m pytest -q -n 8
```

- **`XDG_RUNTIME_DIR` must be short, owned by you and mode 0700.** The socket
  fixtures create a private directory below it for each test, and a Codex
  control socket path must fit in 103 bytes on macOS (107 on Linux). A path
  such as `/private/tmp/st` leaves room for the longest card name in the suite.
  A longer directory makes the Codex launch tests refuse with "socket path is
  too long". Give the physical path (`/private/tmp/...`, not `/tmp/...`): the
  fixture refuses a symbolic link. Several runs can share the directory, because
  each run creates its own private subdirectory.
- **Workers.** Measured on 2026-12-24, a complete run with `-n 8` took 17 to 22
  minutes on a laptop. Other work on the same machine slows it down. To check
  one change, run only the files it touches, one at a time.
- **After a run**, check that none of your pytest workers is still running. A
  run that was interrupted can leave its workers behind.

## Skipped and expected results

A test that needs a Linux facility is marked
`@pytest.mark.linux_only("<facility>")` (the marker is registered in
`tests/conftest.py`). Off Linux it is skipped, and the reason names what is
missing: `/proc` process, descriptor or mount inspection, `SO_PEERCRED` peer
credentials, directory-FD custody stores, `setpriv`, `prctl`, the systemd journal
or the bubblewrap sandbox. On Linux the marker changes nothing. A marker without
a facility is refused on every platform.

These failures are known and are not caused by the marker or by the platform
differences fixed so far:

| test | cause |
|---|---|
| `test_job_run_export.py` (3), `test_job_runs.py` (2) | they use the `shuttle` found on `PATH`; an older installed `shuttle` lacks the features they test |

On macOS (APFS), a process that loses a race to create the same file through
`openat(dir_fd, O_CREAT)` can get `ENOENT` although nothing removed the file or
its folder. The ledger lock retries that open a few times;
`tests/test_ledger_lock.py` takes the lock from many processes at once to show it.

A test that also fails on Linux CI is a real failure, wherever you see it.
