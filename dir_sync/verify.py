"""Verification: re-hash the destination and compare against the source.

Unlike planning, verification *never* uses the size+mtime fast path.
Both trees are scanned with ``compute_hash=True`` so every file's
SHA-256 is compared.  That catches the cases a quick check cannot: a
same-size edit, or a tampered file whose mtime was reset afterwards.

A verification is OK only when there are no mismatches, no missing
files, and no extras.  The CLI exits non-zero otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .planner import check_safety
from .scan import scan_tree


@dataclass
class VerifyReport:
    source: str
    dest: str
    ok_files: list[str] = field(default_factory=list)
    mismatches: list[dict] = field(default_factory=list)  # {path, reason, ...}
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    skipped_symlinks: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.mismatches and not self.missing and not self.extra

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "dest": self.dest,
            "ok": self.ok,
            "counts": {
                "ok": len(self.ok_files),
                "mismatches": len(self.mismatches),
                "missing": len(self.missing),
                "extra": len(self.extra),
                "skipped_symlinks": len(self.skipped_symlinks),
            },
            "ok_files": self.ok_files,
            "mismatches": self.mismatches,
            "missing": self.missing,
            "extra": self.extra,
            "skipped_symlinks": self.skipped_symlinks,
        }


def verify(
    source: str | Path,
    dest: str | Path,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    follow_symlinks: bool = False,
) -> VerifyReport:
    """Compare ``dest`` against ``source`` by content hash."""
    src, dst = check_safety(source, dest)
    src_scan = scan_tree(
        src,
        include=include,
        exclude=exclude,
        follow_symlinks=follow_symlinks,
        compute_hash=True,
    )
    dst_scan = scan_tree(
        dst,
        include=include,
        exclude=exclude,
        follow_symlinks=follow_symlinks,
        compute_hash=True,
    )

    report = VerifyReport(source=str(src), dest=str(dst))
    report.skipped_symlinks = sorted(src_scan.symlinks)

    for rel in sorted(src_scan.files):
        s = src_scan.files[rel]
        d = dst_scan.files.get(rel)
        if d is None:
            if rel in dst_scan.symlinks:
                report.mismatches.append(
                    {"path": rel, "reason": "dest is a symlink, expected regular file"}
                )
            else:
                report.missing.append(rel)
            continue
        if s.size != d.size:
            report.mismatches.append(
                {
                    "path": rel,
                    "reason": f"size differs ({d.size} != {s.size})",
                    "source_sha256": s.sha256,
                    "dest_sha256": d.sha256,
                }
            )
        elif s.sha256 != d.sha256:
            report.mismatches.append(
                {
                    "path": rel,
                    "reason": "SHA-256 differs",
                    "source_sha256": s.sha256,
                    "dest_sha256": d.sha256,
                }
            )
        else:
            report.ok_files.append(rel)

    for rel in sorted(dst_scan.files):
        if rel not in src_scan.files:
            report.extra.append(rel)
    for rel in sorted(dst_scan.symlinks):
        if rel not in src_scan.files and rel not in src_scan.symlinks:
            report.extra.append(rel)

    return report
