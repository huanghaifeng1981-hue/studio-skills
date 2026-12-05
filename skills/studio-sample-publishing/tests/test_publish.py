import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from archive_dirs import check, snapshot
from reserve_number import reserve


class PublishingTests(unittest.TestCase):
    def test_one_owner_after_contention_and_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            owners = [str(uuid4()) for _ in range(12)]
            def attempt(owner):
                try:
                    return reserve(root, "4001", owner)
                except ValueError:  # Another worker may still be writing its marker.
                    return False
            with ThreadPoolExecutor(12) as pool:
                results = list(pool.map(attempt, owners))
            self.assertEqual(results.count(True), 1)
            self.assertEqual([reserve(root, "4001", owner) for owner in owners], results)
            (root / "4002").mkdir()
            with self.assertRaises(ValueError):
                reserve(root, "4002", owners[0])

    def test_empty_directories_survive_resume_and_move(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "标准"
            (template / "PSD" / "空").mkdir(parents=True)
            (template / "服装图" / "子目录").mkdir(parents=True)
            paths = snapshot(template)
            self.assertEqual(paths, ["PSD", "PSD/空"])
            pending = root / "待发布"
            (pending / "PSD").mkdir(parents=True)
            with self.assertRaises(ValueError):
                check(pending, paths)
            check(pending, paths, create=True)
            check(pending, paths, create=True)
            check(pending, paths)
            final = pending.rename(root / "已归档")
            check(final, paths)
