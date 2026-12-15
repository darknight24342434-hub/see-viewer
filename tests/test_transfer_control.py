"""Cooperative pause/resume/cancel checks against real isolated file operations."""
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

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Slot
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from src.bridge_app import catalog, transfer_progress, xmp_sidecar, xmp_workflow


class _Hook(QObject):
    """Synchronous signal observer for deterministic control at worker checkpoints."""

    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    @Slot(object)
    def receive(self, event):
        self.callback(dict(event))


class _SlowReader:
    def __init__(self, stream, delay=0.025):
        self.stream = stream
        self.delay = delay
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self.stream.__exit__(*exc)

    def read(self, size=-1):
        time.sleep(self.delay)
        self.reads += 1
        return self.stream.read(size)

    def __getattr__(self, name):
        return getattr(self.stream, name)


class TransferControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="transfer-control-", dir=base))
        self.sources = self.root / "source"
        self.destination = self.root / "destination"
        self.sources.mkdir()
        self.destination.mkdir()
        self.catalog_path = self.root / "state" / "ratings.json"
        self.legacy_path = self.root / "legacy.json"

    def make_asset(self, name="large.bin", size=12 * 1024 * 1024, *, xmp=False):
        path = self.sources / name
        block = (b"SEE-transfer-control-check-" * 4096)
        with path.open("wb") as stream:
            left = size
            while left:
                chunk = block[:min(left, len(block))]
                stream.write(chunk)
                left -= len(chunk)
        if xmp:
            path.with_name(path.name + ".xmp").write_bytes(
                xmp_sidecar.updated_packet(None, 4, "control-test")
            )
        catalog.atomic_bytes(
            self.catalog_path,
            json.dumps({xmp_workflow.identity(path): {"rating": 4, "label": "kept"}}).encode(),
        )
        return path

    def worker(self, operation, paths):
        return transfer_progress.TransferWorker(
            operation, paths, self.destination, self.catalog_path, self.legacy_path
        )

    def pump_until(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            QTest.qWait(10)
        self.app.processEvents()
        return bool(predicate())

    def wait_finished(self, worker, timeout=8.0):
        self.assertTrue(self.pump_until(lambda: not worker.isRunning(), timeout))
        self.assertTrue(worker.wait(1000))

    def slow_open(self, source, delay=0.025):
        original = Path.open
        readers = []

        def open_path(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            if Path(path) == source and args and args[0] == "rb":
                reader = _SlowReader(stream, delay)
                readers.append(reader)
                return reader
            return stream

        return original, open_path, readers

    def test_pause_ack_stops_actual_reads_until_resume_then_copy_hash_matches(self):
        source = self.make_asset()
        target = self.destination / source.name
        original_identity = xmp_workflow.identity(source)
        worker = self.worker("copy", [source])
        paused = threading.Event()
        latest_written = [0]
        triggered = [False]

        def on_event(item):
            if item.get("event") == "file_bytes_progress":
                latest_written[0] = int(item["written"])
                if latest_written[0] >= 2 * 1024 * 1024 and not triggered[0]:
                    triggered[0] = worker.request_pause()
            elif item.get("event") == "control_state" and item.get("state").paused:
                paused.set()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        original, slow_open, readers = self.slow_open(source)
        try:
            with patch.object(Path, "open", new=slow_open):
                worker.start()
                self.assertTrue(self.pump_until(lambda: worker.control.snapshot().paused, 8.0))
                paused_written = latest_written[0]
                read_count = sum(reader.reads for reader in readers)
                self.assertGreater(paused_written, 0)
                self.assertTrue(worker.control.snapshot().paused)
                QTest.qWait(250)
                self.app.processEvents()
                self.assertEqual(latest_written[0], paused_written, "writes must stop after pause acknowledgement")
                self.assertEqual(sum(reader.reads for reader in readers), read_count, "no next chunk may be read while paused")
                self.assertTrue(worker.resume())
                self.wait_finished(worker)
        finally:
            if worker.isRunning():
                worker.cancel()
                self.wait_finished(worker)
        self.assertIsNone(worker.error)
        self.assertIsNotNone(worker.snapshot)
        self.assertTrue(target.exists())
        self.assertEqual(hashlib.sha256(target.read_bytes()).digest(), hashlib.sha256(source.read_bytes()).digest())
        data = catalog.load_catalog(self.catalog_path, self.legacy_path).data
        self.assertIn(original_identity, data)
        self.assertEqual(data[xmp_workflow.identity(target)], data[original_identity])

    def test_cancel_while_paused_wakes_worker_and_removes_unpublished_copy_temp(self):
        source = self.make_asset()
        original_source = source.read_bytes()
        original_catalog = self.catalog_path.read_bytes()
        worker = self.worker("copy", [source])
        triggered = [False]

        def on_event(item):
            if item.get("event") == "file_bytes_progress" and not triggered[0]:
                triggered[0] = worker.request_pause()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        original, slow_open, _readers = self.slow_open(source)
        with patch.object(Path, "open", new=slow_open):
            worker.start()
            self.assertTrue(self.pump_until(lambda: worker.control.snapshot().paused, 8.0))
            self.assertTrue(worker.cancel())
            self.wait_finished(worker, 4.0)
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertIsNone(worker.snapshot)
        self.assertFalse((self.destination / source.name).exists())
        self.assertFalse(list(self.destination.glob("see-copy-*.tmp")))
        self.assertEqual(source.read_bytes(), original_source)
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)

    def test_cancel_at_bytes_written_before_publish_never_exposes_partial_target(self):
        source = self.make_asset("publish-boundary.bin", 3 * 1024 * 1024)
        target = self.destination / source.name
        worker = self.worker("copy", [source])
        observed = threading.Event()

        def on_event(item):
            if item.get("event") == "file_bytes_written":
                observed.set()
                worker.cancel()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        worker.start()
        self.wait_finished(worker)
        self.assertTrue(observed.is_set())
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertFalse(target.exists(), "the exclusive target must not publish after a pre-publish cancel")
        self.assertTrue(source.exists())
        self.assertFalse(list(self.destination.glob("see-copy-*.tmp")))

    def test_xmp_move_cancel_after_first_pair_rolls_it_back_and_keeps_catalog(self):
        source = self.make_asset("photo.jpg", 4096, xmp=True)
        sidecar = source.with_name(source.name + ".xmp")
        original_assets = {source: source.read_bytes(), sidecar: sidecar.read_bytes()}
        original_catalog = self.catalog_path.read_bytes()
        worker = self.worker("move", [source])
        triggered = [False]

        def on_event(item):
            if item.get("event") == "plan_ready" and item.get("needs_confirmation"):
                worker.approve_plan(True)
            elif item.get("event") == "pair_completed" and int(item.get("completed", 0)) == 1 and not triggered[0]:
                triggered[0] = worker.cancel()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        worker.start()
        self.wait_finished(worker)
        self.assertTrue(triggered[0])
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertIsNone(worker.snapshot)
        for path, contents in original_assets.items():
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), contents)
            self.assertFalse((self.destination / path.name).exists())
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)
        self.assertFalse(list(self.destination.glob("see-copy-*.tmp")))

    def test_cancelled_exdev_move_retains_source_and_cleans_partial_copy(self):
        source = self.make_asset("cross-device.bin", 8 * 1024 * 1024)
        original_bytes = source.read_bytes()
        original_catalog = self.catalog_path.read_bytes()
        target = self.destination / source.name
        worker = self.worker("move", [source])
        triggered = [False]
        original_rename = Path.rename

        def force_exdev(path, destination):
            if Path(path) == source and Path(destination) == target:
                raise OSError(errno.EXDEV, "injected cross-volume boundary")
            return original_rename(path, destination)

        def on_event(item):
            if item.get("event") == "file_bytes_progress" and not triggered[0]:
                triggered[0] = worker.cancel()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        original, slow_open, _readers = self.slow_open(source)
        with patch.object(Path, "rename", new=force_exdev), patch.object(Path, "open", new=slow_open):
            worker.start()
            self.wait_finished(worker)
        self.assertTrue(triggered[0])
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), original_bytes)
        self.assertFalse(target.exists())
        self.assertFalse(list(self.destination.glob("see-copy-*.tmp")))
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)

    def test_late_cancel_is_rejected_after_commit_gate_and_worker_reports_success(self):
        source = self.make_asset("commit.bin", 32 * 1024)
        target = self.destination / source.name
        worker = self.worker("copy", [source])
        commit_entered = threading.Event()
        release_commit = threading.Event()
        original_commit = catalog.CatalogTransaction.commit

        def blocked_commit(transaction):
            commit_entered.set()
            if not release_commit.wait(5):
                raise TimeoutError("test failed to release catalog commit")
            return original_commit(transaction)

        with patch.object(catalog.CatalogTransaction, "commit", new=blocked_commit):
            worker.start()
            try:
                self.assertTrue(commit_entered.wait(5), "worker never reached the catalog commit gate")
                self.assertTrue(worker.control.snapshot().committing)
                self.assertFalse(worker.cancel(), "late cancellation must be rejected once commit is atomic")
            finally:
                release_commit.set()
            self.wait_finished(worker)
        self.assertFalse(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertIsNotNone(worker.snapshot)
        self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_cancel_while_waiting_for_xmp_approval_wakes_worker_without_writes(self):
        source = self.make_asset("approval.jpg", 1024, xmp=True)
        original_catalog = self.catalog_path.read_bytes()
        worker = self.worker("copy", [source])
        triggered = threading.Event()

        def on_event(item):
            if item.get("event") == "plan_ready" and item.get("needs_confirmation"):
                triggered.set()
                worker.cancel()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        worker.start()
        self.wait_finished(worker, 4.0)
        self.assertTrue(triggered.is_set())
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertFalse((self.destination / source.name).exists())
        self.assertFalse((self.destination / (source.name + ".xmp")).exists())
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)

    def test_cancel_cleanup_failure_reports_recoverable_temporary_path(self):
        source = self.make_asset("cleanup.bin", 8 * 1024 * 1024)
        target = self.destination / source.name
        worker = self.worker("copy", [source])
        triggered = [False]
        cleanup_paths = []
        original_unlink = Path.unlink

        def fail_temporary_unlink(path, *args, **kwargs):
            if path.parent == self.destination and path.name.startswith("see-copy-") and path.suffix == ".tmp":
                cleanup_paths.append(path)
                raise PermissionError("injected temporary cleanup denial")
            return original_unlink(path, *args, **kwargs)

        def on_event(item):
            if item.get("event") == "file_bytes_progress" and not triggered[0]:
                triggered[0] = worker.cancel()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        original, slow_open, _readers = self.slow_open(source)
        with patch.object(Path, "open", new=slow_open), patch.object(Path, "unlink", new=fail_temporary_unlink):
            worker.start()
            self.wait_finished(worker)
        self.assertTrue(triggered[0])
        self.assertFalse(worker.cancelled, "a cancellation with failed cleanup must not be reported as complete")
        self.assertTrue(worker.cancel_failed)
        self.assertIsNotNone(worker.error)
        self.assertIn("injected temporary cleanup denial", worker.error)
        self.assertTrue(cleanup_paths)
        self.assertIn(str(cleanup_paths[0]), worker.error)
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        self.assertTrue(cleanup_paths[0].exists(), "unremoved temporary data must remain discoverable")

    def test_exdev_cancel_preserves_changed_published_target_and_source_with_error(self):
        source = self.make_asset("race.bin", 1024 * 1024)
        original_bytes = source.read_bytes()
        target = self.destination / source.name
        external_bytes = b"outside change after publish"
        original_rename = Path.rename
        worker = self.worker("move", [source])
        injected = [False]

        def force_exdev(path, destination):
            if Path(path) == source and Path(destination) == target:
                raise OSError(errno.EXDEV, "injected cross-volume boundary")
            return original_rename(path, destination)

        original_checkpoint = worker.control.checkpoint

        def cancel_after_publish():
            if target.exists() and source.exists() and not injected[0]:
                injected[0] = True
                target.write_bytes(external_bytes)
                worker.cancel()
            original_checkpoint()

        worker.control.checkpoint = cancel_after_publish
        with patch.object(Path, "rename", new=force_exdev):
            worker.start()
            self.wait_finished(worker)
        self.assertTrue(injected[0], "test did not reach the EXDEV post-publish boundary")
        self.assertTrue(source.exists())
        self.assertEqual(source.read_bytes(), original_bytes)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), external_bytes, "external target bytes must be preserved")
        self.assertFalse(worker.cancelled, "a changed published target makes rollback incomplete")
        self.assertTrue(worker.cancel_failed)
        self.assertIsNotNone(worker.error)
        self.assertIn(str(target), worker.error)

    def test_pause_and_cancel_are_rejected_after_rollback_has_started(self):
        source = self.make_asset("rollback.jpg", 1024, xmp=True)
        sidecar = source.with_name(source.name + ".xmp")
        original_assets = {source: source.read_bytes(), sidecar: sidecar.read_bytes()}
        original_catalog = self.catalog_path.read_bytes()
        worker = self.worker("move", [source])
        original_move = xmp_workflow.move_exclusive
        decisions = []

        def fail_sidecar_move(path, target, progress=None, *, control=None):
            if path == sidecar:
                raise OSError("injected XMP pair failure")
            return original_move(path, target, progress, control=control)

        def on_event(item):
            if item.get("event") == "plan_ready" and item.get("needs_confirmation"):
                worker.approve_plan(True)
            elif item.get("event") == "rollback_started":
                decisions.append((worker.request_pause(), worker.cancel()))

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        with patch.object(xmp_workflow, "move_exclusive", new=fail_sidecar_move):
            worker.start()
            self.wait_finished(worker)
        self.assertEqual(decisions, [(False, False)])
        self.assertFalse(worker.cancelled)
        self.assertIsNotNone(worker.error)
        for path, data in original_assets.items():
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), data)
            self.assertFalse((self.destination / path.name).exists())
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)

    def test_cancel_rollback_never_overwrites_new_source_path_and_keeps_recovery_copy(self):
        source = self.make_asset("occupied.jpg", 2048, xmp=True)
        sidecar = source.with_name(source.name + ".xmp")
        photo_bytes = source.read_bytes()
        sidecar_bytes = sidecar.read_bytes()
        foreign_bytes = b"new external file at original source path"
        original_catalog = self.catalog_path.read_bytes()
        target = self.destination / source.name
        worker = self.worker("move", [source])
        injected = [False]

        def on_event(item):
            if item.get("event") == "plan_ready" and item.get("needs_confirmation"):
                worker.approve_plan(True)
            elif item.get("event") == "pair_completed" and int(item.get("completed", 0)) == 1 and not injected[0]:
                injected[0] = True
                source.write_bytes(foreign_bytes)
                worker.cancel()

        hook = _Hook(on_event)
        worker.progress.connect(hook.receive, Qt.ConnectionType.DirectConnection)
        worker.start()
        self.wait_finished(worker)
        self.assertTrue(injected[0])
        self.assertFalse(worker.cancelled)
        self.assertTrue(worker.cancel_failed)
        self.assertIsNotNone(worker.error)
        self.assertIn(str(source), worker.error)
        self.assertEqual(source.read_bytes(), foreign_bytes)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), photo_bytes, "the completed target remains available for recovery")
        self.assertTrue(sidecar.exists())
        self.assertEqual(sidecar.read_bytes(), sidecar_bytes)
        self.assertFalse((self.destination / sidecar.name).exists())
        self.assertEqual(self.catalog_path.read_bytes(), original_catalog)

    def test_gui_pause_cancel_buttons_keep_dialog_open_until_worker_finishes(self):
        source = self.make_asset("dialog.bin", 32 * 1024 * 1024)
        dialog = transfer_progress.TransferProgressDialog(
            "copy", [source], self.destination, self.catalog_path, self.legacy_path
        )
        original, slow_open, _readers = self.slow_open(source)
        with patch.object(Path, "open", new=slow_open):
            dialog.show()
            dialog.start()
            try:
                self.assertTrue(self.pump_until(
                    lambda: dialog.worker.control.snapshot().paused or dialog.worker.control.snapshot().cancel_requested or dialog.byte_progress_bar.isVisible(),
                    3.0,
                ))
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
                self.app.processEvents()
                self.assertTrue(dialog.isVisible())
                self.assertTrue(dialog.worker.isRunning())
                pause_label = "\u66ab\u505c"
                resume_label = "\u7e7c\u7e8c"
                self.assertEqual(dialog.pause_button.text(), pause_label)
                dialog.pause_button.click()
                self.assertTrue(self.pump_until(
                    lambda: dialog.worker.control.snapshot().paused
                    and dialog.pause_button.isEnabled()
                    and dialog.pause_button.text() == resume_label,
                    4.0,
                ))
                self.assertEqual(dialog.speed_label.text(), "")
                self.assertEqual(dialog.eta_label.text(), "")
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
                self.app.processEvents()
                self.assertTrue(dialog.isVisible())
                self.assertTrue(dialog.worker.isRunning())
                QTest.qWait(1700)
                self.app.processEvents()
                self.assertEqual(dialog.speed_label.text(), "")
                self.assertEqual(dialog.eta_label.text(), "")
                resumed_at = time.monotonic()
                dialog.pause_button.click()
                self.assertTrue(self.pump_until(
                    lambda: not dialog.worker.control.snapshot().paused and dialog.pause_button.text() == pause_label,
                    2.0,
                ))
                self.assertTrue(self.pump_until(lambda: len(dialog._byte_rate._samples) >= 2, 3.0))
                self.assertGreaterEqual(dialog._byte_rate._samples[0][0], resumed_at - 0.1)
                dialog.pause_button.click()
                self.assertTrue(self.pump_until(
                    lambda: dialog.worker.control.snapshot().paused
                    and dialog.pause_button.isEnabled()
                    and dialog.pause_button.text() == resume_label,
                    4.0,
                ))
                dialog.cancel_button.click()
                self.assertTrue(self.pump_until(lambda: not dialog.worker.isRunning(), 5.0))
                self.assertTrue(dialog.worker.wait(1000))
                self.assertTrue(self.pump_until(lambda: dialog._result_ready, 2.0))
                self.assertTrue(dialog.worker.cancelled)
                self.assertIsNone(dialog.worker.error)
                self.assertFalse(dialog.pause_button.isVisible())
            finally:
                if dialog.worker.isRunning():
                    dialog.worker.cancel()
                    self.wait_finished(dialog.worker)
                dialog.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
