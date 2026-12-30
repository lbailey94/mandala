"""Unit tests for Wave C snapshot fast-path and FanotifyObserverCache."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from gate_lite.fanotify_observer import (
    FanotifyObserverCache,
    diff_workspace_snapshots,
    fanotify_available,
    snapshot_workspace,
    snapshot_workspace_verified,
)


class TestWaveCScaleAndCache(unittest.TestCase):
    def test_snapshot_workspace_includes_dev_and_ctime_catches_utime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-wc-snap-") as td:
            ws = Path(td)
            f = ws / "a.txt"
            f.write_text("hello", encoding="utf-8")
            st0 = f.stat()
            before = snapshot_workspace(ws)
            self.assertEqual(len(before["a.txt"]), 5)
            self.assertEqual(before["a.txt"][0], st0.st_dev)
            self.assertEqual(before["a.txt"][1], st0.st_ino)
            self.assertEqual(before["a.txt"][2], st0.st_size)

            # Same-length overwrite + restoring original mtime_ns/atime_ns.
            time.sleep(0.01)
            f.write_text("world", encoding="utf-8")
            os.utime(f, ns=(st0.st_atime_ns, st0.st_mtime_ns))
            after = snapshot_workspace(ws)
            # ctime_ns still changes -> tamper detected!
            self.assertEqual(diff_workspace_snapshots(before, after), ("a.txt",))

    def test_snapshot_workspace_verified_metadata_fast_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-wc-ver-") as td:
            ws = Path(td)
            (ws / "sub").mkdir()
            (ws / "sub" / "one.txt").write_text("alpha", encoding="utf-8")
            (ws / "two.txt").write_text("beta", encoding="utf-8")

            m1, h1, c1 = snapshot_workspace_verified(ws)
            self.assertEqual(c1, {"hashed": 2, "reused": 0})
            self.assertTrue(h1["sub/one.txt"].startswith("sha256:"))

            # Unchanged -> zero bytes re-hashed
            m2, h2, c2 = snapshot_workspace_verified(ws, prev_meta=m1, prev_hashes=h1)
            self.assertEqual(c2, {"hashed": 0, "reused": 2})
            self.assertEqual(h2, h1)

            # Modify one file -> only that file re-hashed
            time.sleep(0.01)
            (ws / "two.txt").write_text("beta-2", encoding="utf-8")
            m3, h3, c3 = snapshot_workspace_verified(ws, prev_meta=m2, prev_hashes=h2)
            self.assertEqual(c3, {"hashed": 1, "reused": 1})
            self.assertEqual(h3["sub/one.txt"], h1["sub/one.txt"])
            self.assertNotEqual(h3["two.txt"], h1["two.txt"])

            # hash_all=True forces full re-hash
            _m4, h4, c4 = snapshot_workspace_verified(
                ws, prev_meta=m3, prev_hashes=h3, hash_all=True
            )
            self.assertEqual(c4, {"hashed": 2, "reused": 0})
            self.assertEqual(h4, h3)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux fanotify only")
    def test_fanotify_ro_cache_hit_and_invalidation_on_dir_change(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mandala-wc-cache-") as td:
            ws = Path(td)
            if not fanotify_available(ws):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable")
            (ws / "sub").mkdir()
            (ws / "public.txt").write_text("ok\n", encoding="utf-8")

            cache = FanotifyObserverCache(max_entries=4)
            try:
                obs1 = cache.checkout(ws, walk_subdirs=True)
                self.assertFalse(obs1.cache_hit)
                _ = (ws / "public.txt").read_text(encoding="utf-8")
                s1 = obs1.summarize()
                self.assertEqual(s1["read_paths"], ("public.txt",))
                cache.release(obs1, reusable=True)

                obs2 = cache.checkout(ws, walk_subdirs=True)
                self.assertTrue(obs2.cache_hit)
                _ = (ws / "public.txt").read_text(encoding="utf-8")
                s2 = obs2.summarize()
                self.assertEqual(s2["read_set_sha256"], s1["read_set_sha256"])
                cache.release(obs2, reusable=True)
                self.assertEqual(cache.hits, 1)

                # Mutating a subdir between runs invalidates the cache fail-closed.
                time.sleep(0.01)
                (ws / "newdir").mkdir()
                obs3 = cache.checkout(ws, walk_subdirs=True)
                self.assertFalse(obs3.cache_hit)
                self.assertEqual(cache.invalidations, 1)
                self.assertGreaterEqual(obs3.marked_dirs, 3)
                cache.release(obs3, reusable=False)
                self.assertEqual(len(cache), 0)
            finally:
                cache.clear()


if __name__ == "__main__":
    unittest.main()
