# dir-sync — one-way directory synchroniser (rsync-lite)

`dir-sync` mirrors a source directory tree onto a destination directory
tree, in one direction only: after a sync, the destination contains what
the source contains. It is built from scratch on the Python 3.12 standard
library — no third-party dependencies — and is small enough to read end
to end, while still doing the things a real sync tool must do:

- recursive tree scan recording **size, `mtime_ns`, and SHA-256**,
- a **structured diff plan** (`copy` / `update` / `skip` / `delete` /
  `mkdir` / `rmdir` / `skip-symlink`) where every action carries a
  human-readable reason,
- **dry-run** (`plan`) that prints the plan and changes nothing,
- **atomic file copies** (temp file in the destination directory +
  `os.replace`) that preserve mtime (nanosecond precision) and mode bits,
- **include/exclude glob patterns** (`**` supported, exclude wins),
- an explicit **symlink policy** (skip by default, `--follow-symlinks`
  to copy target content),
- a **JSON sync report** (counts, bytes copied, per-action results,
  duration),
- a **`verify`** command that re-hashes both trees and reports
  mismatches / missing / extra files, exiting non-zero on any difference,
- **safety guards** that refuse overlapping source/destination trees.

## Quick start

```sh
# Preview what would happen (changes nothing)
python -m dir_sync plan ~/photos ~/backup/photos

# Execute the sync
python -m dir_sync sync ~/photos ~/backup/photos

# Mirror exactly, deleting destination files that left the source
python -m dir_sync sync ~/photos ~/backup/photos --delete

# Prove the copy is faithful (full SHA-256 comparison)
python -m dir_sync verify ~/photos ~/backup/photos

# Machine-readable output + a report file
python -m dir_sync sync ~/photos ~/backup/photos --delete --report report.json
python -m dir_sync plan ~/photos ~/backup/photos --json
python -m dir_sync verify ~/photos ~/backup/photos --json
```

Example `plan` output:

```text
MKDIR         2026/trip  (directory missing in dest)
COPY          2026/trip/beach.jpg  (new file)
UPDATE        notes.txt  (content differs (SHA-256 mismatch))
SKIP          readme.md  (identical (fast-path: size+mtime match))
SKIP-SYMLINK  latest  (symlink skipped (use --follow-symlinks to copy target content))
plan: copy=1, mkdir=1, skip=1, skip-symlink=1, update=1; bytes to copy: 4815162
```

Example `verify` output:

```text
OK        2026/trip/beach.jpg
MISMATCH  notes.txt  (SHA-256 differs)
MISSING   2026/trip/map.png
EXTRA     stray.tmp
verify: FAILED (ok=1, mismatches=1, missing=1, extra=1)
```

Exit codes: `0` success (for `verify`, the trees match), `1` verify
found differences or a sync finished with errors, `2` usage or safety
error.

## Commands

| Command | Effect |
|---|---|
| `plan SRC DST [--delete] [--json]` | Scan both trees, print the plan, change nothing. `--delete` includes the deletes a mirroring sync would perform. |
| `sync SRC DST [--delete] [--dry-run] [--report FILE] [--json]` | Execute the plan. `--dry-run` prints the plan and changes nothing. `--report` writes the JSON report. |
| `verify SRC DST [--json]` | Re-hash both trees; list `OK` / `MISMATCH` / `MISSING` / `EXTRA` / `SYMLINK`; exit `1` unless everything matches. |

All commands accept:

| Option | Meaning |
|---|---|
| `--include GLOB` | Only sync files matching `GLOB` (repeatable). |
| `--exclude GLOB` | Never sync files matching `GLOB` (repeatable). Exclude wins over include. |
| `--follow-symlinks` | Copy symlink target content instead of skipping symlinks. |
| `--no-fast-path` | Always hash equal-size files during planning (disable the size+mtime quick check). |

## How the planner decides

For every source file, in order:

1. **Absent from destination → `copy`** ("new file"). If the destination
   path is a symlink, the action is `update` ("dest is a symlink,
   replacing with regular file").
2. **Size differs → `update`** ("size differs (X -> Y)"). No hashing
   needed.
3. **Size equal, `mtime_ns` equal → `skip`** via the fast path
   ("identical (fast-path: size+mtime match)").
4. **Size equal, `mtime_ns` differs → hash both sides.** Equal SHA-256 →
   `skip` ("content identical (SHA-256 match, mtime differs)") — a file
   that was merely touched is not re-copied. Different SHA-256 →
   `update` ("content differs (SHA-256 mismatch)") — this is how a
   **same-size edit** is caught.

Directories: every source directory missing from the destination gets a
`mkdir` action, shallow-first, and **empty source directories are synced
too** (all source directories are created, not only those containing
files).

Destination extras (present only in the destination) get `delete`
(files/symlinks) and `rmdir` (directories, deepest-first) actions **only
with `--delete`**. Without it they appear in the plan as `skip` with
reason "extra in dest, retained (--delete not set)", so the plan always
accounts for every path it saw. A directory that still holds retained
(excluded) content is left in place and reported as skipped.

Action ordering is execution-safe: `mkdir` (shallow → deep), then file
actions by path, then `delete`, then `rmdir` (deep → shallow).

## Fast path vs. verify — read this

Planning uses the classic quick check, the same idea as `rsync`'s
default: **identical size + identical `mtime_ns` ⇒ assumed identical,
without hashing**. It is fast, and after a `dir-sync` run it is also
sound in practice, because copies preserve `mtime_ns` exactly.

But the quick check has a known blind spot: a file edited in place with
the same size *and* its mtime reset afterwards looks unchanged. Two
defences exist:

- `--no-fast-path` makes the planner hash every equal-size file.
- **`verify` always hashes everything.** It never trusts timestamps.
  Use it after important syncs, or on a schedule, to prove the
  destination is a faithful copy. A tampered file with a forged mtime
  is still caught, because its SHA-256 differs.

## Glob semantics

Patterns match against the **relative POSIX path** (`sub/dir/name.txt`)
using two combined stdlib semantics:

- `pathlib.PurePosixPath.match`: `*` matches within one path component,
  `**` matches across components, `?` matches one character, `[...]`
  is a character class. A pattern without a slash (`*.log`) matches the
  file name in any directory.
- `fnmatch.fnmatch`: classic shell-style matching against the whole
  relative path, so `docs/*.md` and `build/*` behave as shell users
  expect.

A trailing slash (`build/`) means "everything under `build/`".
**Exclude wins over include**: a file matching any `--exclude` pattern
is dropped even if it also matches an `--include` pattern. Include
patterns apply to files; directories are always traversed unless an
exclude pattern matches the directory itself, so `--include '*.txt'`
still descends into subdirectories and `--exclude 'build/'` prunes the
whole subtree.

```sh
python -m dir_sync sync src dst --include '*.txt' --include '*.md'
python -m dir_sync sync src dst --exclude '*.log' --exclude 'build/' --exclude '**/__pycache__/**'
python -m dir_sync sync src dst --include 'docs/**'
```

## Symlink policy

- **Default: skip.** Symlinks (to files or directories) are recorded
  during the scan and appear in the plan as `skip-symlink` actions.
  Nothing is created at the destination for them, and destination
  symlinks are treated as extras (deleted only with `--delete`).
- **`--follow-symlinks`: copy target content.** A symlink to a regular
  file is scanned as the file it points to; the destination receives a
  regular file with that content (and the target's mtime/mode). A
  symlink to a directory is descended into.
- **Broken symlinks** have no content to copy; they are reported as
  skipped in both modes.

## Safety guards

Before any scan or write, the source/destination pair is validated
(`check_safety`, comparing `Path.resolve()`d paths so symlinked aliases
are caught). The sync is refused with a clear error and exit code `2`
when:

- the source does not exist or is not a directory,
- the destination exists but is not a directory,
- source and destination are the **same** directory,
- the destination is **inside** the source (the sync would recurse into
  its own output), or
- the source is **inside** the destination (a `--delete` sync could
  erase the source itself).

## Atomic copies and metadata

Each copy writes to a `.dirsync-tmp-*` temp file **in the destination
directory** (same filesystem, so the rename is atomic), streams the
bytes, `fsync`s, applies the source's metadata with `shutil.copystat`
(permission bits + timestamps), then `os.replace`s the temp file onto
the destination path. Finally `os.utime(..., ns=...)` re-applies the
exact nanosecond mtime and the mode bits are set explicitly. Readers
therefore see either the complete old file or the complete new file —
never a partial one — and if a copy fails mid-way the temp file is
removed and the previous destination file is untouched.

## JSON sync report

`sync --report report.json` (or `--json` to print) produces:

```json
{
  "source": "/home/user/photos",
  "dest": "/home/user/backup/photos",
  "dry_run": false,
  "delete": true,
  "started_at": "2026-12-11T02:44:00+00:00",
  "duration_s": 0.0421,
  "counts": {"copy": 3, "mkdir": 1, "skip": 120, "update": 1},
  "bytes_copied": 4815162,
  "actions": [
    {"action": "copy", "path": "2026/trip/beach.jpg", "status": "done",
     "reason": "new file", "bytes_copied": 4815162}
  ],
  "errors": []
}
```

Per-action `status` is one of `done`, `skipped`, `dry-run`, `error`.

## Library use

```python
from dir_sync import sync, verify, scan_tree, build_plan

plan, report = sync("src", "dst", delete=True, exclude=["*.log"])
print(plan.counts(), report.bytes_copied)

result = verify("src", "dst")
assert result.ok, result.to_dict()
```

## Architecture

```text
dir_sync/
  scan.py      tree walk; FileEntry(size, mtime_ns, sha256 lazy/eager);
               glob include/exclude; symlink recording
  planner.py   check_safety(); build_plan(): scans -> ordered [Action]
               with reasons (fast-path + hash fallback)
  executor.py  atomic_copy(); execute_plan(); SyncReport (JSON);
               sync() = safety -> scan -> plan -> execute
  verify.py    always-hash comparison -> VerifyReport
  cli.py       argparse: plan / sync / verify, exit codes 0/1/2
  __main__.py  python -m dir_sync
tests/
  test_dir_sync.py   planner, executor, verify, globs, symlinks, safety
  test_cli.py        CLI via main() and via `python -m dir_sync`
```

The data flow is deliberately one-directional and each stage is pure
until the executor: scanning reads the filesystem, planning is a pure
function of two scans (hashing on demand), execution is the only stage
that writes.

## Running the tests

```sh
python3 -m unittest discover -s tests -v
```

46 tests cover: identical trees → empty plan (all skip); new file →
copy; same-size change caught by hash; mtime-only change → skip via
hash; fast-path vs. `--no-fast-path` behaviour; `--delete` removing
extras only with the flag; dry-run changing nothing; verify catching a
tampered file (including with a forged mtime) and a missing file;
include/exclude globs (including `**` and directory patterns); symlinks
skipped by default, followed on request, broken links recorded; nested
and empty directories; atomic copy preserving mtime and mode; safety
guards (dest-inside-source, source-inside-dest, same directory); and
CLI smoke tests for `plan` / `sync` / `verify` via both `main()` and
`python -m dir_sync`.

## Limitations

One-way only (no bidirectional merge or conflict resolution); no
network transport (both trees are local paths — mount remote storage
first if needed); no delta transfer (changed files are copied whole);
hardlinks are copied as independent files; extended attributes and
ownership are not preserved (mode bits and timestamps are).
