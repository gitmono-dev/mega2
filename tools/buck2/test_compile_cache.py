"""Run with python3 -B tools/buck2/test_compile_cache.py on Linux."""
import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import compile_cache as cache


class CompileCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a, self.b, self.c = ("a" * 64, "b" * 64, "c" * 64)

    def test_bounded_job_budget_respects_affinity_quota_and_memory(self):
        def choose(cpus, quota, memory, high="max"):
            for file, value in (("cpu.max", quota), ("memory.max", memory), ("memory.high", high)):
                (self.root / file).write_text(str(value) + "\n")
            with mock.patch.object(cache.os, "sched_getaffinity", return_value=set(range(cpus))):
                return cache.cargo_jobs(self.root)

        gib = 2**30
        self.assertEqual(choose(14, "max 100000", 20 * gib), 8)
        self.assertEqual(choose(2, "max 100000", 20 * gib), 2)
        self.assertEqual(choose(14, "350000 100000", 20 * gib), 3)
        self.assertEqual(choose(14, "50000 100000", 20 * gib), 1)
        self.assertEqual(choose(14, "max 100000", 20 * gib, 10 * gib), 3)
        self.assertEqual(choose(14, "max 100000", 3 * gib), 1)
        self.assertEqual(choose(14, "max 100000", "max"), 2)
        with mock.patch.object(cache.os, "sched_getaffinity", side_effect=OSError):
            self.assertEqual(cache.cargo_jobs(self.root), 2)
        self.assertEqual(choose(14, "max 100000", "max", 12 * gib), 4)
        self.assertEqual(choose(14, "broken", 20 * gib), 2)
        self.assertEqual(choose(14, "100000 0", "max"), 2)
        self.assertEqual(choose(14, "100000 100000", "unknown"), 1)
        with mock.patch.object(cache.os, "sched_getaffinity", return_value={0}):
            self.assertEqual(cache.cargo_jobs(self.root / "missing"), 1)

    def test_scope_toolchain_inputs_and_builder_separate_slots(self):
        (self.root / "inputs.sha256").write_text("locked")
        recipe = self.root / "recipe"
        recipe.write_text("old")
        with mock.patch.object(cache, "SDK", self.root), mock.patch.object(
            cache.subprocess, "check_output", return_value=b"compiler"
        ) as tool:
            key = cache.compatibility(self.a, recipe)
            self.assertEqual(key, cache.compatibility(self.a, recipe))
            self.assertNotEqual(key, cache.compatibility(self.b, recipe))
            tool.return_value = b"v2"
            self.assertNotEqual(key, cache.compatibility(self.a, recipe))
            tool.return_value = b"compiler"
            (self.root / "inputs.sha256").write_text("new dependencies")
            self.assertNotEqual(key, cache.compatibility(self.a, recipe))
            (self.root / "inputs.sha256").write_text("locked")
            recipe.write_text("new builder")
            self.assertNotEqual(key, cache.compatibility(self.a, recipe))
            for bad in ("", "../target", "A" * 64, "d" * 63, "e" * 64 + "\n"):
                with self.assertRaises(ValueError):
                    cache.compatibility(bad, recipe)

    def test_concurrent_writer_cannot_reuse_or_evict_a_busy_slot(self):
        with cache.reserve(self.root, self.a, 2) as (one, _, stamp):
            self.assertIsNone(stamp)
            (one / "private").write_text("first")
            with cache.reserve(self.root, self.a, 2) as same:
                self.assertIsNone(same)
            with cache.reserve(self.root, self.b, 2) as (two, _, stamp):
                self.assertNotEqual(one, two)
                self.assertIsNone(stamp)
                self.assertFalse((two / "private").exists())
                with cache.reserve(self.root, self.c, 2) as third:
                    self.assertIsNone(third)
            with cache.reserve(self.root, self.c, 2) as (three, _, stamp):
                self.assertEqual(three, two)
                self.assertIsNone(stamp)
            self.assertEqual((one / "private").read_text(), "first")
        with cache.reserve(self.root, self.a, 2) as (warm, _, stamp):
            self.assertEqual(warm, one)
            self.assertIsNotNone(stamp)
            self.assertEqual((warm / "private").read_text(), "first")

    def test_slot_reassignment_discards_private_state(self):
        with cache.reserve(self.root, self.a, 1) as (slot, _, _):
            (slot / "private").touch()
        with cache.reserve(self.root, self.b, 1) as (slot, _, stamp):
            self.assertIsNone(stamp)
            self.assertFalse((slot / "private").exists())

    def test_missing_or_wrong_owner_falls_back_without_mutation(self):
        root = self.root / "mount"
        with mock.patch.object(cache, "ROOT", root), mock.patch.object(cache, "build") as build:
            self.assertEqual(cache.main(self.a, None, None), cache.BYPASS)
            self.assertFalse(root.exists())
            root.mkdir(mode=0o700)
            with mock.patch.object(cache.os, "getuid", return_value=root.stat().st_uid + 1):
                self.assertEqual(cache.main(self.a, None, None), cache.BYPASS)
            root.chmod(0o755)
            self.assertEqual(cache.main(self.a, None, None), cache.BYPASS)
            self.assertEqual(list(root.iterdir()), [])
            build.assert_not_called()

    def test_failure_does_not_publish(self):
        with self.assertRaises(RuntimeError):
            with cache.reserve(self.root, self.a) as (slot, _, _):
                (slot / "partial").touch()
                raise RuntimeError("cancel")
        with cache.reserve(self.root, self.a) as (slot, _, stamp):
            self.assertIsNone(stamp)
            self.assertFalse((slot / "partial").exists())

    def test_termination_does_not_publish(self):
        with cache.reserve(self.root, self.a):
            pass
        pid = os.fork()
        if pid == 0:
            try:
                with cache.reserve(self.root, self.a) as (slot, _, stamp):
                    (slot / "partial").touch()
                    os._exit(0 if stamp is not None else 2)
            finally:
                os._exit(3)
        self.assertEqual(os.waitpid(pid, 0)[1], 0)
        with cache.reserve(self.root, self.a) as (slot, _, stamp):
            self.assertIsNone(stamp)
            self.assertFalse((slot / "partial").exists())

    def test_unmanaged_content_and_directory_links_are_never_recycled(self):
        other = self.root / "personal"
        other.mkdir(mode=0o700)
        (other / "keep").touch()
        (self.root / "v1-0").symlink_to(other, target_is_directory=True)
        private = self.root / "v1-1"
        private.mkdir(mode=0o700)
        (private / "keep").touch()
        with cache.reserve(self.root, self.a, 2) as session:
            self.assertIsNone(session)
        self.assertTrue((other / "keep").exists())
        self.assertTrue((private / "keep").exists())

    def test_same_size_old_mtime_change_and_deleted_file_are_detected(self):
        with contextlib.chdir(self.root):
            work = self.root / "work"
            work.mkdir()
            Path("src").mkdir()
            files = ["src/main.rs", "src/lib.rs", "src/extra.rs"]
            for path in files:
                Path(path).write_bytes(b"aaa")
                os.utime(path, ns=(1, 1))
            self.assertEqual(cache.project(work, files, None), (3, 0, False))
            lib = work / "package/src/lib.rs"
            stamp = lib.stat().st_mtime_ns
            self.assertEqual(cache.project(work, files, stamp), (0, 0, False))
            self.assertEqual(lib.stat().st_mtime_ns, stamp)
            Path(files[0]).write_bytes(b"bbb")
            os.utime(files[0], ns=(1, 1))
            self.assertEqual(cache.project(work, files[:-1], 1), (1, 1, False))
            self.assertFalse((work / "package" / files[-1]).exists())
            self.assertEqual((work / "package" / files[0]).read_bytes(), b"bbb")
            self.assertGreater(lib.stat().st_mtime_ns, 1)
            (work / "target").mkdir()
            Path(files[0]).write_bytes(b"ccc")
            self.assertEqual(cache.project(work, files[:-1], 2**62), (1, 0, True))
            self.assertFalse((work / "target").exists())

    def test_links_traversal_and_absolute_inputs_are_rejected(self):
        with contextlib.chdir(self.root):
            Path("payload").write_bytes(b"unchanged")
            Path("link").symlink_to("payload")
            for i, path in enumerate(("../payload", str(self.root / "payload"), "link")):
                work = self.root / str(i)
                work.mkdir()
                with self.assertRaises(ValueError):
                    cache.project(work, [path], None)
            self.assertEqual(Path("payload").read_bytes(), b"unchanged")


if __name__ == "__main__":
    unittest.main()
