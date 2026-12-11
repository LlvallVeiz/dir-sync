"""Tree scanning for dir-sync.

Scanning walks a directory tree once and records, for every regular file,
its size and modification time (``mtime_ns``) and -- lazily or eagerly --
its SHA-256 content hash.

Two hashing modes exist, and the distinction is deliberate:

* **Fast path (default for planning).**  The scan records ``size`` and
  ``mtime_ns`` only.  The planner later assumes two files with identical
  size *and* identical ``mtime_ns`` are identical, without hashing them.
  When size matches but ``mtime_ns`` differs, the planner hashes both
  sides on demand (see :func:`FileEntry.ensure_hash`) and compares content.
  This mirrors the classic ``rsync`` quick check (size + mtime), with a
  hash fallback whenever the quick check is inconclusive.

* **Always-hash (``compute_hash=True``).**  Every file is hashed during the
  scan.  The ``verify`` command always uses this mode: verification must
  not trust timestamps, because a tampered file can keep its old size and
  have its mtime reset.

Glob filtering
--------------
Include/exclude patterns are matched against the *relative POSIX path* of
each file (``sub/dir/name.txt``).  Matching combines two stdlib semantics:

* :meth:`pathlib.PurePosixPath.match` -- ``*`` matches within one path
  component, ``**`` matches across components, ``?`` matches one character,
  ``[...]`` is a character class.  A pattern without a slash (``*.log``)
  matches the file name in any directory.
* :func:`fnmatch.fnmatch` -- the classic shell-style match against the
  whole relative path, so ``docs/*.md`` and ``build/*`` behave as shell
  users expect.

A file is kept when it matches the include list (or the include list is
empty) and matches *no* exclude pattern.  **Exclude always wins over
include.**  A pattern ending in ``/`` (``build/``) matches everything under
that directory.  Directories are traversed unless an exclude pattern
matches the directory itself (or a parent of it); include patterns apply
to files, so ``--include '*.txt'`` still descends into subdirectories.

Symlinks
--------
By default symlinks are *not* followed: they are recorded separately in
``ScanResult.symlinks`` and the planner emits ``skip-symlink`` actions for
them.  With ``follow_symlinks=True`` a symlink to a regular file is
scanned as the file it points to (its content is what gets copied), and a
symlink to a directory is descended into.  Broken symlinks are recorded
as symlinks in both modes (there is no content to copy).
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

_CHUNK = 1024 * 256


def hash_file(path: Path) -> str:
    """Return the SHA-256 hex digest of a file's content."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class FileEntry:
    """One regular file found during a scan."""

    rel: str  # relative POSIX path, e.g. "sub/dir/name.txt"
    path: Path  # absolute (or root-joined) path on disk
    size: int
    mtime_ns: int
    mode: int  # permission bits (st_mode & 0o7777)
    sha256: str | None = None  # filled lazily or eagerly, see module docs

    def ensure_hash(self) -> str:
        """Compute and cache this file's SHA-256 if not already known."""
        if self.sha256 is None:
            self.sha256 = hash_file(self.path)
        return self.sha256


@dataclass
class SymlinkEntry:
    """One symlink found during a scan (not followed)."""

    rel: str
    path: Path
    target: str  # raw link target as stored on disk
    broken: bool = False


@dataclass
class ScanResult:
    """Everything a scan found under one root."""

    root: Path
    exists: bool = True
    files: dict[str, FileEntry] = field(default_factory=dict)
    dirs: set[str] = field(default_factory=set)  # relative POSIX dirs, no "." root
    symlinks: dict[str, SymlinkEntry] = field(default_factory=dict)

    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.files.values())


def _match_one(pattern: str, rel_posix: str) -> bool:
    """True if a single glob pattern matches a relative POSIX path."""
    pat = pattern.strip()
    if not pat:
        return False
    # "build/" means "everything under build/".
    if pat.endswith("/"):
        prefix = pat.rstrip("/")
        if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
            return True
        pat = prefix + "/**"
    pure = PurePosixPath(rel_posix)
    try:
        if pure.match(pat):
            return True
    except (ValueError, IndexError):  # malformed pattern edge cases
        pass
    if fnmatch.fnmatch(rel_posix, pat):
        return True
    # fnmatch has no ** semantics; "a/**" should also cover "a/b/c".
    if pat.endswith("/**"):
        base = pat[:-3]
        if rel_posix == base or rel_posix.startswith(base + "/"):
            return True
    if pat.startswith("**/"):
        if fnmatch.fnmatch(rel_posix, pat[3:]) or pure.match(pat[3:]):
            return True
    return False


def matches_any(patterns: list[str], rel_posix: str) -> bool:
    return any(_match_one(pat, rel_posix) for pat in patterns)


def is_included(
    rel_posix: str,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> bool:
    """Decide whether a file survives the include/exclude filters.

    Exclude wins: any exclude match drops the file even if an include
    pattern also matches.
    """
    if exclude and matches_any(exclude, rel_posix):
        return False
    if include and not matches_any(include, rel_posix):
        return False
    return True


def _dir_is_excluded(rel_posix: str, exclude: list[str] | None) -> bool:
    """True if a directory should not be traversed at all.

    A directory is pruned when an exclude pattern matches the directory
    path itself or the directory as a prefix (``build/``, ``build/**``,
    ``build``).  Include patterns never prune directories.
    """
    if not exclude:
        return False
    if matches_any(exclude, rel_posix):
        return True
    # Pattern "build/**" also excludes the "build" dir itself.
    return matches_any(exclude, rel_posix + "/placeholder")


def scan_tree(
    root: str | Path,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    follow_symlinks: bool = False,
    compute_hash: bool = False,
) -> ScanResult:
    """Recursively scan ``root``.

    A missing root yields an empty result with ``exists=False`` (used for
    a destination that has not been created yet).  A root that exists but
    is not a directory raises :class:`NotADirectoryError`.
    """
    root_path = Path(root)
    result = ScanResult(root=root_path)
    if not root_path.exists():
        result.exists = False
        return result
    if not root_path.is_dir():
        raise NotADirectoryError(f"not a directory: {root_path}")

    for dirpath, dirnames, filenames in os.walk(
        root_path, topdown=True, followlinks=follow_symlinks
    ):
        current = Path(dirpath)
        rel_dir = current.relative_to(root_path).as_posix()
        if rel_dir == ".":
            rel_dir = ""

        # Prune / classify subdirectories deterministically.
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            if child.is_symlink() and not follow_symlinks:
                result.symlinks[child_rel] = SymlinkEntry(
                    rel=child_rel,
                    path=child,
                    target=os.readlink(child),
                    broken=not child.exists(),
                )
                continue  # do not descend (os.walk will not either: followlinks off)
            if _dir_is_excluded(child_rel, exclude):
                continue
            kept_dirs.append(name)
            result.dirs.add(child_rel)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            child = current / name
            child_rel = f"{rel_dir}/{name}" if rel_dir else name
            if child.is_symlink() and not follow_symlinks:
                result.symlinks[child_rel] = SymlinkEntry(
                    rel=child_rel,
                    path=child,
                    target=os.readlink(child),
                    broken=not child.exists(),
                )
                continue
            if child.is_symlink() and follow_symlinks and not child.exists():
                # Broken symlink: no content exists to copy.
                result.symlinks[child_rel] = SymlinkEntry(
                    rel=child_rel,
                    path=child,
                    target=os.readlink(child),
                    broken=True,
                )
                continue
            if not is_included(child_rel, include, exclude):
                continue
            stat = child.stat()  # follows symlinks when follow_symlinks
            entry = FileEntry(
                rel=child_rel,
                path=child,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                mode=stat.st_mode & 0o7777,
            )
            if compute_hash:
                entry.sha256 = hash_file(child)
            result.files[child_rel] = entry

    return result
