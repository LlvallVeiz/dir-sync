"""Plan execution: atomic copies, deletes, and the JSON sync report.

Atomic copy protocol (per file):

1. Create a temp file **in the destination directory** (same filesystem,
   so the final rename is atomic): ``.dirsync-tmp-*``.
2. Stream the source bytes into it and ``fsync``.
3. Apply the source's metadata to the temp file: permission bits and
   timestamps via :func:`shutil.copystat`.
4. :func:`os.replace` the temp file onto the destination path -- readers
   see either the old file or the complete new file, never a partial one.
5. Re-apply ``mtime_ns`` exactly with :func:`os.utime` (nanosecond
   precision), so a later fast-path scan sees size+mtime match and can
   skip re-hashing.

If anything fails mid-copy the temp file is removed and the previous
destination file (if any) is left untouched.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .planner import (
    COPY,
    DELETE,
    MKDIR,
    RMDIR,
    SKIP,
    SKIP_SYMLINK,
    UPDATE,
    Plan,
    build_plan,
    check_safety,
)
from .scan import scan_tree

_CHUNK = 1024 * 256


@dataclass
class ActionResult:
    kind: str
    rel: str
    status: str  # "done" | "skipped" | "dry-run" | "error"
    reason: str = ""
    bytes_copied: int = 0

    def to_dict(self) -> dict:
        return {
            "action": self.kind,
            "path": self.rel,
            "status": self.status,
            "reason": self.reason,
            "bytes_copied": self.bytes_copied,
        }


@dataclass
class SyncReport:
    source: str
    dest: str
    dry_run: bool
    delete: bool
    started_at: str
    duration_s: float = 0.0
    counts: dict[str, int] = field(default_factory=dict)
    bytes_copied: int = 0
    results: list[ActionResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "dest": self.dest,
            "dry_run": self.dry_run,
            "delete": self.delete,
            "started_at": self.started_at,
            "duration_s": round(self.duration_s, 6),
            "counts": self.counts,
            "bytes_copied": self.bytes_copied,
            "actions": [r.to_dict() for r in self.results],
            "errors": self.errors,
        }

    def write_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        return target


def atomic_copy(source: Path, dest: Path) -> int:
    """Copy ``source`` onto ``dest`` atomically; return bytes copied."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_stat = source.stat()
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=".dirsync-tmp-", suffix=".part"
    )
    tmp = Path(tmp_name)
    copied = 0
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
            while True:
                chunk = inp.read(_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                copied += len(chunk)
            out.flush()
            os.fsync(out.fileno())
        # Preserve mode bits + timestamps on the temp file before replace,
        # so the file that lands at dest already carries source metadata.
        shutil.copystat(source, tmp)
        os.replace(tmp, dest)
        # copystat preserves mtime; utime with ns guarantees exact equality
        # even on filesystems/tools that round timestamps.
        os.utime(dest, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
        os.chmod(dest, src_stat.st_mode & 0o7777)
    except BaseException:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
    return copied


def execute_plan(
    plan: Plan,
    source: str | Path,
    dest: str | Path,
    dry_run: bool = False,
    delete: bool = False,
) -> SyncReport:
    """Execute (or, with ``dry_run``, merely describe) a plan."""
    src_root = Path(source)
    dst_root = Path(dest)
    started = datetime.now(timezone.utc).isoformat()
    start = time.monotonic()
    report = SyncReport(
        source=str(src_root),
        dest=str(dst_root),
        dry_run=dry_run,
        delete=delete,
        started_at=started,
        counts=plan.counts(),
    )

    if not dry_run:
        dst_root.mkdir(parents=True, exist_ok=True)

    for action in plan.actions:
        if dry_run:
            status = "skipped" if action.kind in (SKIP, SKIP_SYMLINK) else "dry-run"
            report.results.append(
                ActionResult(action.kind, action.rel, status, action.reason)
            )
            continue
        try:
            if action.kind == MKDIR:
                (dst_root / action.rel).mkdir(parents=True, exist_ok=True)
                report.results.append(
                    ActionResult(action.kind, action.rel, "done", action.reason)
                )
            elif action.kind in (COPY, UPDATE):
                copied = atomic_copy(src_root / action.rel, dst_root / action.rel)
                report.bytes_copied += copied
                report.results.append(
                    ActionResult(
                        action.kind, action.rel, "done", action.reason, copied
                    )
                )
            elif action.kind == DELETE:
                target = dst_root / action.rel
                if target.is_symlink() or target.is_file():
                    target.unlink()
                report.results.append(
                    ActionResult(action.kind, action.rel, "done", action.reason)
                )
            elif action.kind == RMDIR:
                target = dst_root / action.rel
                try:
                    target.rmdir()
                    report.results.append(
                        ActionResult(action.kind, action.rel, "done", action.reason)
                    )
                except OSError:
                    # Still holds excluded/retained content: leave it.
                    report.results.append(
                        ActionResult(
                            action.kind,
                            action.rel,
                            "skipped",
                            "directory not empty, retained",
                        )
                    )
            else:  # SKIP, SKIP_SYMLINK
                report.results.append(
                    ActionResult(action.kind, action.rel, "skipped", action.reason)
                )
        except OSError as exc:
            message = f"{action.kind} {action.rel}: {exc}"
            report.errors.append(message)
            report.results.append(
                ActionResult(action.kind, action.rel, "error", message)
            )

    report.duration_s = time.monotonic() - start
    return report


def sync(
    source: str | Path,
    dest: str | Path,
    delete: bool = False,
    dry_run: bool = False,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    follow_symlinks: bool = False,
    fast_path: bool = True,
) -> tuple[Plan, SyncReport]:
    """Full pipeline: safety check -> scan -> plan -> execute."""
    src, dst = check_safety(source, dest)
    src_scan = scan_tree(
        src, include=include, exclude=exclude, follow_symlinks=follow_symlinks
    )
    dst_scan = scan_tree(
        dst, include=include, exclude=exclude, follow_symlinks=follow_symlinks
    )
    plan = build_plan(src_scan, dst_scan, delete=delete, fast_path=fast_path)
    report = execute_plan(plan, src, dst, dry_run=dry_run, delete=delete)
    return plan, report
