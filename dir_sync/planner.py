"""Diff planner: turn two scans into a structured, ordered action list.

Planner rules (per source file, in order):

1. File absent from the destination        -> ``copy``   (new file)
2. Size differs                             -> ``update`` (size differs)
3. Size equal, ``mtime_ns`` equal, fast path-> ``skip``   (fast-path:
   identical size+mtime, assumed identical without hashing)
4. Size equal, ``mtime_ns`` differs         -> hash both sides:
   hashes equal -> ``skip`` (content identical, only mtime changed);
   hashes differ -> ``update`` (content differs -- this is how a
   same-size edit is caught)
5. With ``fast_path=False`` rule 3 is skipped: equal-size files are
   always hashed, so even a same-size, same-mtime tamper is caught.

Directories: every source directory missing from the destination gets a
``mkdir`` action (empty source directories are synced too).  Source
symlinks that were not followed get ``skip-symlink`` actions.

Destination extras (files/dirs present only in the destination) get
``delete`` / ``rmdir`` actions **only** when ``delete=True``.  Without
it they are recorded as ``skip`` with reason "extra in dest, retained",
so a plan always accounts for every path it saw.

Action ordering is execution-safe: ``mkdir`` shallow-first, then
``copy``/``update``/``skip``/``skip-symlink`` by path, then ``delete``
by path, then ``rmdir`` deepest-first (a directory can only be removed
once its files are gone).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .scan import ScanResult

COPY = "copy"
UPDATE = "update"
SKIP = "skip"
DELETE = "delete"
MKDIR = "mkdir"
RMDIR = "rmdir"
SKIP_SYMLINK = "skip-symlink"

MUTATING = {COPY, UPDATE, DELETE, MKDIR, RMDIR}


class SyncSafetyError(Exception):
    """Raised when a sync would be unsafe (overlapping trees, bad roots)."""


def check_safety(source: str | Path, dest: str | Path) -> tuple[Path, Path]:
    """Validate a source/destination pair; return resolved paths.

    Refuses (raising :class:`SyncSafetyError`) when:

    * the source does not exist or is not a directory,
    * the destination exists but is not a directory,
    * source and destination are the same directory,
    * the destination is inside the source (sync would recurse into
      its own output), or the source is inside the destination (a
      ``--delete`` sync could erase the source itself).

    Paths are compared after :meth:`Path.resolve`, so symlinked aliases
    of the same directory are caught too.
    """
    src = Path(source).resolve()
    dst = Path(dest).resolve()
    if not src.exists():
        raise SyncSafetyError(f"source does not exist: {source}")
    if not src.is_dir():
        raise SyncSafetyError(f"source is not a directory: {source}")
    if dst.exists() and not dst.is_dir():
        raise SyncSafetyError(f"destination exists and is not a directory: {dest}")
    if src == dst:
        raise SyncSafetyError("source and destination are the same directory")
    if dst.is_relative_to(src):
        raise SyncSafetyError(
            f"destination is inside source ({dst} is under {src}); refusing to sync"
        )
    if src.is_relative_to(dst):
        raise SyncSafetyError(
            f"source is inside destination ({src} is under {dst}); refusing to sync"
        )
    return src, dst


@dataclass
class Action:
    """One planned step. ``reason`` explains, in plain words, why."""

    kind: str
    rel: str
    reason: str
    size: int = 0  # source size for copy/update, dest size for delete

    def to_dict(self) -> dict:
        return {
            "action": self.kind,
            "path": self.rel,
            "reason": self.reason,
            "size": self.size,
        }


@dataclass
class Plan:
    """An ordered list of actions plus summary helpers."""

    actions: list[Action] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for action in self.actions:
            result[action.kind] = result.get(action.kind, 0) + 1
        return result

    def bytes_to_copy(self) -> int:
        return sum(a.size for a in self.actions if a.kind in (COPY, UPDATE))

    def mutating(self) -> list[Action]:
        return [a for a in self.actions if a.kind in MUTATING]

    def is_empty(self) -> bool:
        """True when nothing would change (only skips)."""
        return not self.mutating()

    def to_dict(self) -> dict:
        return {
            "counts": self.counts(),
            "bytes_to_copy": self.bytes_to_copy(),
            "actions": [a.to_dict() for a in self.actions],
        }


def _depth(rel: str) -> int:
    return rel.count("/")


def build_plan(
    src: ScanResult,
    dst: ScanResult,
    delete: bool = False,
    fast_path: bool = True,
) -> Plan:
    """Build the sync plan that would make ``dst`` mirror ``src``."""
    mkdirs: list[Action] = []
    file_actions: list[Action] = []
    deletes: list[Action] = []
    rmdirs: list[Action] = []

    # Directories first (shallow -> deep).  The destination root itself
    # is created by the executor; source dirs missing in dest get mkdir.
    for rel in sorted(src.dirs, key=lambda r: (_depth(r), r)):
        if rel not in dst.dirs:
            mkdirs.append(Action(MKDIR, rel, "directory missing in dest"))

    for rel in sorted(src.files):
        s = src.files[rel]
        d = dst.files.get(rel)
        if d is None:
            if rel in dst.symlinks:
                file_actions.append(
                    Action(
                        UPDATE,
                        rel,
                        "dest is a symlink, replacing with regular file",
                        s.size,
                    )
                )
            else:
                file_actions.append(Action(COPY, rel, "new file", s.size))
            continue
        if s.size != d.size:
            file_actions.append(
                Action(UPDATE, rel, f"size differs ({d.size} -> {s.size})", s.size)
            )
            continue
        if fast_path and s.mtime_ns == d.mtime_ns:
            file_actions.append(
                Action(SKIP, rel, "identical (fast-path: size+mtime match)")
            )
            continue
        # Size equal but mtime differs (or fast path disabled): hash.
        if s.ensure_hash() == d.ensure_hash():
            reason = (
                "content identical (SHA-256 match, mtime differs)"
                if s.mtime_ns != d.mtime_ns
                else "content identical (SHA-256 match)"
            )
            file_actions.append(Action(SKIP, rel, reason))
        else:
            file_actions.append(
                Action(UPDATE, rel, "content differs (SHA-256 mismatch)", s.size)
            )

    for rel in sorted(src.symlinks):
        entry = src.symlinks[rel]
        reason = "symlink skipped (use --follow-symlinks to copy target content)"
        if entry.broken:
            reason = "broken symlink skipped"
        file_actions.append(Action(SKIP_SYMLINK, rel, reason))

    # Destination extras.
    for rel in sorted(dst.files):
        if rel not in src.files:
            if delete:
                deletes.append(
                    Action(DELETE, rel, "extra in dest (--delete)", dst.files[rel].size)
                )
            else:
                file_actions.append(
                    Action(SKIP, rel, "extra in dest, retained (--delete not set)")
                )
    for rel in sorted(dst.symlinks):
        if rel not in src.files and rel not in src.symlinks:
            if delete:
                deletes.append(Action(DELETE, rel, "extra symlink in dest (--delete)"))
            else:
                file_actions.append(
                    Action(SKIP, rel, "extra symlink in dest, retained (--delete not set)")
                )
    for rel in sorted(dst.dirs, key=lambda r: (-_depth(r), r)):
        if rel not in src.dirs:
            if delete:
                rmdirs.append(Action(RMDIR, rel, "extra directory in dest (--delete)"))
            else:
                file_actions.append(
                    Action(
                        SKIP, rel, "extra directory in dest, retained (--delete not set)"
                    )
                )

    file_actions.sort(key=lambda a: (a.rel, a.kind))
    return Plan(actions=mkdirs + file_actions + deletes + rmdirs)
