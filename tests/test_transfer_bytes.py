"""Independent byte-progress tests using disposable SEE fixtures only."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialog

from src.bridge_app import catalog, transfer_progress, xmp_workflow


class TransferBytesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="transfer-bytes-", dir=base))
        self.source_dir = self.root / "source"
        self.destination = self.root / "destination"
        self.source_dir.mkdir()
        self.destination.mkdir()
        self.catalog_path = self.root / "state" / "ratings.json"
        self.legacy_path = self.root / "legacy.json"
        catalog.atomic_bytes(self.catalog_path, b"{}")

    @staticmethod
    def digest(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
        return h.hexdigest()

    def make_payload(self, path: Path, size: int) -> str:
        seed = bytes(range(256))
        block = (seed * 4096)[:1024 * 1024]
        remaining = size
        with path.open("wb") as stream:
            while remaining:
                chunk = block[:min(len(block), remaining)]
                stream.write(chunk)
                remaining -= len(chunk)
        return self.digest(path)

    def test_streamed_copy_reports_actual_multichunk_bytes_and_hash(self):
        source = self.source_dir / "multi-chunk.bin"
        expected_hash = self.make_payload(source, 5 * 1024 * 1024 + 137)
        target = self.destination / source.name
        events = []
        # Deterministic monotonic ticks expose each real 1 MiB write through the normal throttle.
        ticks = iter([0.11, 0.22, 0.33, 0.44, 0.55, 0.66, 0.77, 0.88])
        with patch.object(xmp_workflow.time, "monotonic", side_effect=lambda: next(ticks, 1.0)):
            xmp_workflow.copy_exclusive(source, target, events.append)
        byte_events = [item for item in events if item["event"].startswith("file_bytes_")]
        progress = [item for item in byte_events if item["event"] == "file_bytes_progress"]
        self.assertGreaterEqual(len(progress), 4)
        self.assertEqual(byte_events[0]["event"], "file_bytes_started")
        self.assertEqual(byte_events[-1]["event"], "file_bytes_written")
        self.assertEqual(byte_events[0]["total_bytes"], source.stat().st_size)
        self.assertEqual(byte_events[-1]["written"], source.stat().st_size)
        counts = [item["written"] for item in byte_events]
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(target.stat().st_size, source.stat().st_size)
        self.assertEqual(self.digest(target), expected_hash)
        self.assertTrue(any(item["event"] == "file_publish_started" for item in events))

    def test_empty_and_small_files_report_zero_and_exact_final_counts(self):
        for name, payload in (("empty.bin", b""), ("small.bin", b"hello\x00world")):
            with self.subTest(name=name):
                source = self.source_dir / name
                target = self.destination / name
                source.write_bytes(payload)
                events = []
                xmp_workflow.copy_exclusive(source, target, events.append)
                by_name = [item for item in events if item["event"].startswith("file_bytes_")]
                self.assertEqual(by_name[0]["event"], "file_bytes_started")
                self.assertEqual(by_name[-1]["event"], "file_bytes_written")
                self.assertEqual(by_name[0]["total_bytes"], len(payload))
                self.assertEqual(by_name[-1]["written"], len(payload))
                self.assertEqual(target.read_bytes(), payload)

    def test_missing_source_does_not_leave_temporary_output(self):
        source = self.source_dir / "unreadable-input.bin"
        source.write_bytes(b"exists but cannot be opened")
        target = self.destination / source.name
        original_open = Path.open

        def deny_source_open(path, mode="r", *args, **kwargs):
            if path == source and mode == "rb":
                raise PermissionError("injected source open failure")
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", new=deny_source_open):
            with self.assertRaises(PermissionError):
                xmp_workflow.copy_exclusive(source, target)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_same_volume_move_emits_no_byte_progress(self):
        source = self.source_dir / "fast-rename.bin"
        expected = self.make_payload(source, 1024 * 1024)
        target = self.destination / source.name
        events = []
        xmp_workflow.move_exclusive(source, target, events.append)
        self.assertFalse(source.exists())
        self.assertEqual(self.digest(target), expected)
        self.assertEqual(events, [])

    def test_exdev_move_falls_back_to_streamed_copy_then_removes_source(self):
        source = self.source_dir / "cross-volume.bin"
        expected = self.make_payload(source, 2 * 1024 * 1024 + 7)
        target = self.destination / source.name
        events = []
        original_rename = Path.rename

        def exdev_once(path, destination):
            if path == source:
                raise OSError(errno.EXDEV, "cross-device link")
            return original_rename(path, destination)

        with patch.object(Path, "rename", new=exdev_once):
            xmp_workflow.move_exclusive(source, target, events.append)
        self.assertFalse(source.exists())
        self.assertEqual(self.digest(target), expected)
        started = [item for item in events if item["event"] == "file_bytes_started"]
        finished = [item for item in events if item["event"] == "file_bytes_written"]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["mode"], "move-fallback")
        self.assertEqual(finished[0]["written"], target.stat().st_size)

    def test_same_volume_move_never_reports_fake_speed_or_eta(self):
        source = self.source_dir / "same-volume.bin"
        source.write_bytes(b"data")
        dialog = transfer_progress.TransferProgressDialog(
            "move", [source], self.destination, self.catalog_path, self.legacy_path,
        )
        events = []
        dialog.worker.progress.connect(events.append)
        dialog.worker.start()
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertFalse(any(item.get("event", "").startswith("file_bytes_") for item in events))
        self.assertEqual(dialog.speed_label.text(), "")
        self.assertEqual(dialog.eta_label.text(), "")
        self.assertFalse(source.exists())
        self.assertEqual((self.destination / source.name).read_bytes(), b"data")

    def test_fsync_and_publish_failures_roll_back_prior_pairs(self):
        sources = [self.source_dir / "a.bin", self.source_dir / "b.bin"]
        sources[0].write_bytes(b"first" * 100)
        sources[1].write_bytes(b"second" * 100)
        original_catalog = self.catalog_path.read_bytes()
        for failure_site in ("fsync", "link"):
            with self.subTest(failure_site=failure_site):
                # Fresh destination and plan per injected failure.
                for child in self.destination.iterdir():
                    child.unlink()
                plan = xmp_workflow.preview_file_operation(
                    "copy", sources, self.catalog_path, self.legacy_path, destination=self.destination,
                )
                events = []
                if failure_site == "fsync":
                    original = os.fsync
                    count = {"value": 0}

                    def fail_second_fsync(fd):
                        count["value"] += 1
                        if count["value"] == 2:
                            raise OSError("injected fsync failure")
                        return original(fd)

                    context = patch.object(xmp_workflow.os, "fsync", side_effect=fail_second_fsync)
                else:
                    original = os.link
                    fail_target = self.destination / "b.bin"

                    def fail_second_link(temp, target, *args, **kwargs):
                        if Path(target) == fail_target:
                            raise OSError("injected publish-link failure")
                        return original(temp, target, *args, **kwargs)

                    context = patch.object(xmp_workflow.os, "link", side_effect=fail_second_link)
                with context, self.assertRaises(xmp_workflow.XmpError) as caught:
                    xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
                self.assertIn("injected", str(caught.exception))
                self.assertTrue(all(path.exists() for path in sources))
                self.assertEqual(list(self.destination.iterdir()), [])
                self.assertEqual(self.catalog_path.read_bytes(), original_catalog)
                self.assertIn("file_publish_started", [item["event"] for item in events])
                self.assertIn("rollback_completed", [item["event"] for item in events])

    def test_byte_observer_exception_does_not_break_copy(self):
        source = self.source_dir / "observer.bin"
        expected = self.make_payload(source, 1024 * 1024 + 5)
        target = self.destination / source.name

        def broken(event):
            raise RuntimeError("observer failure")

        xmp_workflow.copy_exclusive(source, target, broken)
        self.assertEqual(self.digest(target), expected)

    def test_catalog_commit_failure_rolls_back_files_after_byte_writes(self):
        sources = [self.source_dir / "commit-a.bin", self.source_dir / "commit-b.bin"]
        for index, source in enumerate(sources):
            source.write_bytes((f"asset-{index}" * 100).encode())
        original_catalog = self.catalog_path.read_bytes()
        plan = xmp_workflow.preview_file_operation(
            "copy", sources, self.catalog_path, self.legacy_path, destination=self.destination,
        )
        events = []
        with patch.object(catalog.CatalogTransaction, "commit", side_effect=OSError("injected commit error")):
            with self.assertRaises(xmp_workflow.XmpError) as caught:
                xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
        self.assertIn("injected commit error", str(caught.exception))
        self.assertEqual(len([item for item in events if item["event"] == "file_bytes_written"]), 2)
        self.assertNotIn("catalog_commit_completed", [item["event"] for item in events])
        self.assertIn("rollback_completed", [item["event"] for item in events])
        self.assertTrue(all(source.exists() for source in sources))
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)

    def test_rate_eta_stall_and_large_integer_counts(self):
        estimator = transfer_progress.ByteRateEstimator(window_seconds=2.0, stale_seconds=1.5)
        estimator.reset(0, now=0.0)
        rate, eta = estimator.estimate(1024 * 1024, 4 * 1024 * 1024, now=1.0)
        self.assertEqual(rate, 1024 * 1024)
        self.assertEqual(eta, 3.0)
        rate, eta = estimator.estimate(2 * 1024 * 1024, 4 * 1024 * 1024, now=2.0)
        self.assertEqual(rate, 1024 * 1024)
        self.assertEqual(eta, 2.0)
        self.assertEqual(estimator.snapshot(now=3.6), (None, None))

        huge = 2**31 + 123_456_789
        estimator.reset(0, now=10.0)
        rate, eta = estimator.estimate(huge, huge * 2, now=11.0)
        self.assertEqual(rate, huge)
        self.assertEqual(eta, 1.0)

    def test_gui_event_loop_stays_responsive_during_real_publish_wait(self):
        source = self.source_dir / "slow-publish.bin"
        expected = self.make_payload(source, 3 * 1024 * 1024)
        dialog = transfer_progress.TransferProgressDialog(
            "copy", [source], self.destination, self.catalog_path, self.legacy_path,
        )
        fsync_entered = threading.Event()
        original_fsync = os.fsync

        def slow_fsync(fd):
            fsync_entered.set()
            time.sleep(0.35)
            return original_fsync(fd)

        heartbeat = {"ticks": 0, "publish": False, "status": ""}
        timer = QTimer(dialog)
        timer.setInterval(10)

        def tick():
            heartbeat["ticks"] += 1
            if fsync_entered.is_set() and dialog.byte_status_label.text().startswith("正在完成寫入"):
                heartbeat["publish"] = True
                heartbeat["status"] = dialog.byte_status_label.text()
            if dialog._result_ready:
                timer.stop()
                dialog.accept()

        timer.timeout.connect(tick)
        timer.start()
        with patch.object(xmp_workflow.os, "fsync", side_effect=slow_fsync):
            dialog.start()
            dialog.exec()
        timer.stop()
        self.assertTrue(dialog.worker.wait(5000))
        self.assertGreater(heartbeat["ticks"], 0)
        self.assertTrue(heartbeat["publish"])
        self.assertIn("完成寫入", heartbeat["status"])
        self.assertEqual(self.digest(self.destination / source.name), expected)
        self.assertIsNotNone(dialog.snapshot)
        self.assertEqual(dialog.speed_label.text(), "")
        self.assertEqual(dialog.eta_label.text(), "")

    def test_byte_bar_keeps_counts_above_two_gibibytes(self):
        source = self.source_dir / "large-sparse-fixture.bin"
        source.write_bytes(b"")
        dialog = transfer_progress.TransferProgressDialog(
            "copy", [source], self.destination, self.catalog_path, self.legacy_path,
        )
        total = 2**31 + 987_654_321
        written = 2**31 + 123_456_789
        dialog._start_byte_progress({"total_bytes": total, "mode": "copy"})
        dialog._update_byte_progress({"total_bytes": total, "written": written})
        self.assertEqual(dialog._byte_written, written)
        self.assertEqual(dialog.byte_progress_bar.maximum(), 1_000_000)
        self.assertEqual(dialog.byte_progress_bar.value(), round(written * 1_000_000 / total))
        self.assertIn("2.1 GiB", dialog.byte_status_label.text())

        # Engine monotonic stamps must survive delayed GUI delivery; the timer's current
        # clock is used only to age the rolling window and clear stale speed/ETA.
        dialog._start_byte_progress({"total_bytes": 10 * 1024 * 1024, "mode": "copy", "monotonic_time": 100.0})
        with patch.object(transfer_progress.time, "monotonic", return_value=101.0):
            dialog._update_byte_progress({
                "total_bytes": 10 * 1024 * 1024,
                "written": 5 * 1024 * 1024,
                "monotonic_time": 101.0,
            })
            self.assertEqual(dialog.speed_label.text(), "5.0 MiB/s")
            self.assertEqual(dialog.eta_label.text(), "本檔剩餘約 0:01")
        with patch.object(transfer_progress.time, "monotonic", return_value=103.0):
            dialog._refresh_rate_labels()
        self.assertEqual(dialog.speed_label.text(), "")
        self.assertEqual(dialog.eta_label.text(), "")


if __name__ == "__main__":
    unittest.main()
