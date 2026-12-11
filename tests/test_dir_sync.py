"""Tests for dir-sync: scan, planner, executor, verify, safety, globs."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dir_sync import (  # noqa: E402
    SyncSafetyError,
    atomic_copy,
    build_plan,
    check_safety,
    hash_file,
    is_included,
    scan_tree,
    sync,
    verify,
)
from dir_sync.planner import COPY, DELETE, MKDIR, RMDIR, SKIP, SKIP_SYMLINK, UPDATE  # noqa: E402


class DirSyncTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.src = self.root / "src"
        self.dst = self.root / "dst"
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, base: Path, rel: str, data: bytes) -> Path:
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def plan(self, **kwargs):
        return build_plan(scan_tree(self.src), scan_tree(self.dst), **kwargs)

    def kinds(self, plan, kind):
        return sorted(a.rel for a in plan.actions if a.kind == kind)


class TestPlanner(DirSyncTestBase):
    def test_identical_trees_empty_plan_all_skip(self):
        self.write(self.src, "a.txt", b"hello")
        self.write(self.src, "sub/b.txt", b"world")
        sync(self.src, self.dst)
        plan = self.plan()
        self.assertTrue(plan.is_empty())
        self.assertEqual(self.kinds(plan, SKIP), ["a.txt", "sub/b.txt"])
        self.assertEqual(plan.bytes_to_copy(), 0)

    def test_new_file_is_copy(self):
        self.write(self.src, "new.txt", b"data")
        plan = self.plan()
        self.assertEqual(self.kinds(plan, COPY), ["new.txt"])
        action = [a for a in plan.actions if a.kind == COPY][0]
        self.assertEqual(action.reason, "new file")
        self.assertEqual(action.size, 4)

    def test_changed_file_different_size_is_update(self):
        self.write(self.src, "a.txt", b"longer content")
        self.write(self.dst, "a.txt", b"short")
        plan = self.plan()
        self.assertEqual(self.kinds(plan, UPDATE), ["a.txt"])
        self.assertIn("size differs", plan.actions[0].reason)

    def test_changed_file_same_size_detected_by_hash(self):
        # Same length, different bytes: only the hash can catch this.
        src_file = self.write(self.src, "a.txt", b"AAAA")
        dst_file = self.write(self.dst, "a.txt", b"BBBB")
        # Force different mtimes so the planner takes the hash path.
        os.utime(dst_file, ns=(1_000_000_000, 1_000_000_000))
        os.utime(src_file, ns=(2_000_000_000, 2_000_000_000))
        plan = self.plan()
        self.assertEqual(self.kinds(plan, UPDATE), ["a.txt"])
        self.assertIn("SHA-256", plan.actions[0].reason)

    def test_mtime_only_change_same_content_is_skip_via_hash(self):
        src_file = self.write(self.src, "a.txt", b"same content")
        dst_file = self.write(self.dst, "a.txt", b"same content")
        os.utime(src_file, ns=(3_000_000_000, 3_000_000_000))
        os.utime(dst_file, ns=(1_000_000_000, 1_000_000_000))
        plan = self.plan()
        self.assertEqual(self.kinds(plan, SKIP), ["a.txt"])
        self.assertIn("SHA-256 match", plan.actions[0].reason)
        self.assertTrue(plan.is_empty())

    def test_fast_path_skips_hash_when_size_and_mtime_match(self):
        # Same size + same mtime but different content: the fast path
        # (documented rsync-style quick check) assumes identical...
        src_file = self.write(self.src, "a.txt", b"AAAA")
        dst_file = self.write(self.dst, "a.txt", b"BBBB")
        stamp = (5_000_000_000, 5_000_000_000)
        os.utime(src_file, ns=stamp)
        os.utime(dst_file, ns=stamp)
        fast = self.plan(fast_path=True)
        self.assertEqual(self.kinds(fast, SKIP), ["a.txt"])
        self.assertIn("fast-path", fast.actions[0].reason)
        # ...while fast_path=False always hashes and catches it.
        strict = build_plan(scan_tree(self.src), scan_tree(self.dst), fast_path=False)
        self.assertEqual(self.kinds(strict, UPDATE), ["a.txt"])

    def test_nested_dirs_get_mkdir_shallow_first(self):
        self.write(self.src, "a/b/c/deep.txt", b"deep")
        plan = self.plan()
        self.assertEqual(self.kinds(plan, MKDIR), ["a", "a/b", "a/b/c"])
        mkdir_order = [a.rel for a in plan.actions if a.kind == MKDIR]
        self.assertEqual(mkdir_order, ["a", "a/b", "a/b/c"])
        # mkdirs precede the copy that needs them.
        kinds_in_order = [a.kind for a in plan.actions]
        self.assertLess(max(i for i, k in enumerate(kinds_in_order) if k == MKDIR),
                        kinds_in_order.index(COPY))

    def test_empty_source_dirs_are_synced(self):
        (self.src / "empty" / "nested").mkdir(parents=True)
        plan, _ = sync(self.src, self.dst)
        self.assertEqual(self.kinds(plan, MKDIR), ["empty", "empty/nested"])
        self.assertTrue((self.dst / "empty" / "nested").is_dir())

    def test_delete_only_with_flag(self):
        self.write(self.src, "keep.txt", b"k")
        self.write(self.dst, "extra.txt", b"x")
        self.write(self.dst, "olddir/inner.txt", b"y")

        plan_no_delete = self.plan(delete=False)
        self.assertEqual(self.kinds(plan_no_delete, DELETE), [])
        self.assertEqual(self.kinds(plan_no_delete, RMDIR), [])
        sync(self.src, self.dst, delete=False)
        self.assertTrue((self.dst / "extra.txt").exists())

        plan_delete = self.plan(delete=True)
        self.assertEqual(self.kinds(plan_delete, DELETE), ["extra.txt", "olddir/inner.txt"])
        self.assertEqual(self.kinds(plan_delete, RMDIR), ["olddir"])
        sync(self.src, self.dst, delete=True)
        self.assertFalse((self.dst / "extra.txt").exists())
        self.assertFalse((self.dst / "olddir").exists())
        self.assertTrue((self.dst / "keep.txt").exists())

    def test_plan_to_dict_is_json_serialisable(self):
        self.write(self.src, "a.txt", b"hi")
        payload = json.loads(json.dumps(self.plan().to_dict()))
        self.assertEqual(payload["counts"], {"copy": 1})
        self.assertEqual(payload["bytes_to_copy"], 2)
        self.assertEqual(payload["actions"][0]["action"], "copy")


class TestSyncExecution(DirSyncTestBase):
    def test_sync_copies_content_and_nested_files(self):
        self.write(self.src, "top.txt", b"top")
        self.write(self.src, "a/b/c.txt", b"nested")
        plan, report = sync(self.src, self.dst)
        self.assertTrue(report.ok)
        self.assertEqual((self.dst / "top.txt").read_bytes(), b"top")
        self.assertEqual((self.dst / "a/b/c.txt").read_bytes(), b"nested")
        self.assertEqual(report.bytes_copied, 9)
        self.assertEqual(report.counts.get("copy"), 2)

    def test_sync_creates_missing_dest(self):
        self.write(self.src, "a.txt", b"hi")
        missing_dst = self.root / "brand-new-dst"
        _, report = sync(self.src, missing_dst)
        self.assertTrue(report.ok)
        self.assertEqual((missing_dst / "a.txt").read_bytes(), b"hi")

    def test_dry_run_changes_nothing(self):
        self.write(self.src, "a.txt", b"new")
        self.write(self.dst, "a.txt", b"old-content")
        self.write(self.dst, "extra.txt", b"extra")
        before = {p: p.read_bytes() for p in self.dst.rglob("*") if p.is_file()}
        _, report = sync(self.src, self.dst, delete=True, dry_run=True)
        after = {p: p.read_bytes() for p in self.dst.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(report.bytes_copied, 0)
        self.assertTrue(report.dry_run)
        statuses = {r.rel: r.status for r in report.results}
        self.assertEqual(statuses["a.txt"], "dry-run")

    def test_atomic_copy_preserves_mtime_and_mode(self):
        source = self.write(self.src, "a.txt", b"payload")
        stamp_ns = 1_234_567_890_123_456_789
        os.utime(source, ns=(stamp_ns, stamp_ns))
        os.chmod(source, 0o640)
        dest = self.dst / "a.txt"
        copied = atomic_copy(source, dest)
        self.assertEqual(copied, 7)
        stat = dest.stat()
        self.assertEqual(stat.st_mtime_ns, stamp_ns)
        self.assertEqual(stat.st_mode & 0o777, 0o640)
        # No temp files left behind.
        leftovers = [p.name for p in self.dst.iterdir() if ".dirsync-tmp-" in p.name]
        self.assertEqual(leftovers, [])

    def test_sync_is_idempotent_second_run_copies_nothing(self):
        self.write(self.src, "a.txt", b"one")
        self.write(self.src, "sub/b.txt", b"two")
        sync(self.src, self.dst)
        plan, report = sync(self.src, self.dst)
        self.assertTrue(plan.is_empty())
        self.assertEqual(report.bytes_copied, 0)

    def test_report_json_shape(self):
        self.write(self.src, "a.txt", b"abc")
        _, report = sync(self.src, self.dst)
        out = self.root / "report.json"
        report.write_json(out)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["bytes_copied"], 3)
        self.assertEqual(payload["counts"], {"copy": 1})
        self.assertIn("duration_s", payload)
        self.assertEqual(payload["actions"][0]["status"], "done")
        self.assertEqual(payload["errors"], [])


class TestVerify(DirSyncTestBase):
    def test_verify_ok_after_sync(self):
        self.write(self.src, "a.txt", b"alpha")
        self.write(self.src, "sub/b.txt", b"beta")
        sync(self.src, self.dst)
        report = verify(self.src, self.dst)
        self.assertTrue(report.ok)
        self.assertEqual(sorted(report.ok_files), ["a.txt", "sub/b.txt"])

    def test_verify_catches_tampered_dest_file(self):
        self.write(self.src, "a.txt", b"original")
        sync(self.src, self.dst)
        # Tamper: same size, and reset mtime to the source's mtime so a
        # size+mtime quick check would be fooled. Verify hashes, so it
        # must still catch this.
        dest_file = self.dst / "a.txt"
        dest_file.write_bytes(b"TAMPERED")
        src_stat = (self.src / "a.txt").stat()
        os.utime(dest_file, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
        report = verify(self.src, self.dst)
        self.assertFalse(report.ok)
        self.assertEqual([m["path"] for m in report.mismatches], ["a.txt"])
        self.assertIn("SHA-256", report.mismatches[0]["reason"])

    def test_verify_catches_missing_and_extra(self):
        self.write(self.src, "a.txt", b"a")
        self.write(self.src, "b.txt", b"b")
        sync(self.src, self.dst)
        (self.dst / "b.txt").unlink()
        self.write(self.dst, "stray.txt", b"s")
        report = verify(self.src, self.dst)
        self.assertFalse(report.ok)
        self.assertEqual(report.missing, ["b.txt"])
        self.assertEqual(report.extra, ["stray.txt"])


class TestGlobs(DirSyncTestBase):
    def test_include_filter(self):
        self.write(self.src, "a.txt", b"a")
        self.write(self.src, "b.log", b"b")
        self.write(self.src, "sub/c.txt", b"c")
        scan = scan_tree(self.src, include=["*.txt"])
        self.assertEqual(sorted(scan.files), ["a.txt", "sub/c.txt"])

    def test_exclude_filter_and_exclude_wins(self):
        self.write(self.src, "a.txt", b"a")
        self.write(self.src, "keep.txt", b"k")
        self.write(self.src, "sub/skip.txt", b"s")
        scan = scan_tree(self.src, include=["*.txt"], exclude=["skip.txt"])
        self.assertEqual(sorted(scan.files), ["a.txt", "keep.txt"])

    def test_double_star_and_dir_patterns(self):
        self.write(self.src, "docs/a.md", b"a")
        self.write(self.src, "docs/deep/b.md", b"b")
        self.write(self.src, "src/c.py", b"c")
        self.write(self.src, "build/out.bin", b"o")
        scan = scan_tree(self.src, exclude=["build/"])
        self.assertNotIn("build/out.bin", scan.files)
        scan2 = scan_tree(self.src, include=["docs/**"])
        self.assertEqual(sorted(scan2.files), ["docs/a.md", "docs/deep/b.md"])

    def test_is_included_semantics(self):
        self.assertTrue(is_included("x/y.txt", include=["*.txt"]))
        self.assertFalse(is_included("x/y.log", include=["*.txt"]))
        self.assertFalse(is_included("x/y.txt", include=["*.txt"], exclude=["y.txt"]))
        self.assertTrue(is_included("anything", include=None, exclude=None))

    def test_glob_filters_apply_to_sync(self):
        self.write(self.src, "a.txt", b"a")
        self.write(self.src, "debug.log", b"log")
        sync(self.src, self.dst, exclude=["*.log"])
        self.assertTrue((self.dst / "a.txt").exists())
        self.assertFalse((self.dst / "debug.log").exists())


class TestSymlinks(DirSyncTestBase):
    def _make_link(self):
        target = self.write(self.src, "real.txt", b"real content")
        link = self.src / "link.txt"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        return link

    def test_symlink_skipped_by_default(self):
        self._make_link()
        plan, report = sync(self.src, self.dst)
        self.assertEqual(self.kinds(plan, SKIP_SYMLINK), ["link.txt"])
        self.assertFalse((self.dst / "link.txt").exists())
        self.assertTrue((self.dst / "real.txt").exists())

    def test_follow_symlinks_copies_target_content(self):
        self._make_link()
        plan, _ = sync(self.src, self.dst, follow_symlinks=True)
        self.assertEqual(self.kinds(plan, SKIP_SYMLINK), [])
        dest_link = self.dst / "link.txt"
        self.assertTrue(dest_link.is_file())
        self.assertFalse(dest_link.is_symlink())
        self.assertEqual(dest_link.read_bytes(), b"real content")

    def test_broken_symlink_recorded_not_copied(self):
        link = self.src / "broken.txt"
        try:
            link.symlink_to(self.src / "does-not-exist.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        scan = scan_tree(self.src, follow_symlinks=True)
        self.assertIn("broken.txt", scan.symlinks)
        self.assertTrue(scan.symlinks["broken.txt"].broken)
        self.assertNotIn("broken.txt", scan.files)


class TestSafety(DirSyncTestBase):
    def test_dest_inside_source_refused(self):
        inside = self.src / "backup"
        with self.assertRaises(SyncSafetyError):
            check_safety(self.src, inside)
        with self.assertRaises(SyncSafetyError):
            sync(self.src, inside)

    def test_source_inside_dest_refused(self):
        with self.assertRaises(SyncSafetyError):
            check_safety(self.src, self.root)

    def test_same_directory_refused(self):
        with self.assertRaises(SyncSafetyError):
            check_safety(self.src, self.src)

    def test_missing_source_refused(self):
        with self.assertRaises(SyncSafetyError):
            check_safety(self.root / "nope", self.dst)

    def test_dest_file_refused(self):
        a_file = self.write(self.root, "afile", b"x")
        with self.assertRaises(SyncSafetyError):
            check_safety(self.src, a_file)

    def test_sibling_dirs_allowed(self):
        src, dst = check_safety(self.src, self.dst)
        self.assertEqual(src, self.src.resolve())
        self.assertEqual(dst, self.dst.resolve())


class TestScan(DirSyncTestBase):
    def test_scan_records_size_mtime_and_hash(self):
        path = self.write(self.src, "a.txt", b"hello world")
        scan = scan_tree(self.src, compute_hash=True)
        entry = scan.files["a.txt"]
        self.assertEqual(entry.size, 11)
        self.assertEqual(entry.mtime_ns, path.stat().st_mtime_ns)
        self.assertEqual(entry.sha256, hash_file(path))

    def test_scan_lazy_hash(self):
        self.write(self.src, "a.txt", b"lazy")
        entry = scan_tree(self.src).files["a.txt"]
        self.assertIsNone(entry.sha256)
        digest = entry.ensure_hash()
        self.assertEqual(len(digest), 64)
        self.assertEqual(entry.sha256, digest)

    def test_scan_missing_root_is_empty(self):
        scan = scan_tree(self.root / "ghost")
        self.assertFalse(scan.exists)
        self.assertEqual(scan.files, {})

    def test_scan_file_root_raises(self):
        path = self.write(self.root, "f.txt", b"x")
        with self.assertRaises(NotADirectoryError):
            scan_tree(path)


if __name__ == "__main__":
    unittest.main()
