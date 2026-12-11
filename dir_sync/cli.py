"""Command-line interface: ``plan``, ``sync``, and ``verify``.

Exit codes: ``0`` success (for ``verify``: trees match), ``1`` verify
found differences or a sync finished with errors, ``2`` usage or safety
error (bad paths, overlapping trees, unreadable input).
"""

from __future__ import annotations

import argparse
import json
import sys

from .executor import sync as run_sync
from .planner import SyncSafetyError, build_plan, check_safety
from .scan import scan_tree
from .verify import verify as run_verify


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("source", help="source directory")
    parser.add_argument("dest", help="destination directory")
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="GLOB",
        help="only sync files matching GLOB (repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="never sync files matching GLOB; wins over --include (repeatable)",
    )
    parser.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="copy symlink target content instead of skipping symlinks",
    )
    parser.add_argument(
        "--no-fast-path",
        action="store_true",
        help="always hash equal-size files (disable the size+mtime quick check)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dir-sync",
        description="One-way directory synchroniser (rsync-lite).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="print the sync plan, change nothing")
    _add_common(p_plan)
    p_plan.add_argument(
        "--delete", action="store_true", help="include deletes of dest extras in the plan"
    )
    p_plan.add_argument("--json", action="store_true", help="print the plan as JSON")

    p_sync = sub.add_parser("sync", help="execute the sync")
    _add_common(p_sync)
    p_sync.add_argument(
        "--delete", action="store_true", help="delete dest files that are not in source"
    )
    p_sync.add_argument(
        "--dry-run", action="store_true", help="show what would happen, change nothing"
    )
    p_sync.add_argument(
        "--report", metavar="FILE", help="write a JSON sync report to FILE"
    )
    p_sync.add_argument("--json", action="store_true", help="print the report as JSON")

    p_verify = sub.add_parser(
        "verify", help="re-hash dest vs source; exit non-zero on any difference"
    )
    _add_common(p_verify)
    p_verify.add_argument("--json", action="store_true", help="print the result as JSON")

    return parser


def _print_plan(plan) -> None:
    for action in plan.actions:
        print(f"{action.kind.upper():<13} {action.rel}  ({action.reason})")
    counts = plan.counts()
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no actions"
    print(f"plan: {summary}; bytes to copy: {plan.bytes_to_copy()}")


def _cmd_plan(args) -> int:
    src, dst = check_safety(args.source, args.dest)
    src_scan = scan_tree(
        src, include=args.include, exclude=args.exclude,
        follow_symlinks=args.follow_symlinks,
    )
    dst_scan = scan_tree(
        dst, include=args.include, exclude=args.exclude,
        follow_symlinks=args.follow_symlinks,
    )
    plan = build_plan(
        src_scan, dst_scan, delete=args.delete, fast_path=not args.no_fast_path
    )
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2))
    else:
        _print_plan(plan)
    return 0


def _cmd_sync(args) -> int:
    plan, report = run_sync(
        args.source,
        args.dest,
        delete=args.delete,
        dry_run=args.dry_run,
        include=args.include,
        exclude=args.exclude,
        follow_symlinks=args.follow_symlinks,
        fast_path=not args.no_fast_path,
    )
    if args.report:
        report.write_json(args.report)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_plan(plan)
        mode = "dry-run" if report.dry_run else "sync"
        print(
            f"{mode}: {report.bytes_copied} bytes copied, "
            f"{len(report.errors)} errors, {report.duration_s:.3f}s"
        )
        if args.report:
            print(f"report written to {args.report}")
    for error in report.errors:
        print(f"error: {error}", file=sys.stderr)
    return 0 if report.ok else 1


def _cmd_verify(args) -> int:
    report = run_verify(
        args.source,
        args.dest,
        include=args.include,
        exclude=args.exclude,
        follow_symlinks=args.follow_symlinks,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        for rel in report.ok_files:
            print(f"OK        {rel}")
        for item in report.mismatches:
            print(f"MISMATCH  {item['path']}  ({item['reason']})")
        for rel in report.missing:
            print(f"MISSING   {rel}")
        for rel in report.extra:
            print(f"EXTRA     {rel}")
        for rel in report.skipped_symlinks:
            print(f"SYMLINK   {rel}  (skipped)")
        verdict = "verify: OK" if report.ok else "verify: FAILED"
        print(
            f"{verdict} "
            f"(ok={len(report.ok_files)}, mismatches={len(report.mismatches)}, "
            f"missing={len(report.missing)}, extra={len(report.extra)})"
        )
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "sync":
            return _cmd_sync(args)
        if args.command == "verify":
            return _cmd_verify(args)
    except SyncSafetyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (NotADirectoryError, FileNotFoundError, PermissionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
