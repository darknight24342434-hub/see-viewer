"""Real isolated copy/move transactions and transfer-progress state checks."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QEventLoop, QObject, QThread, QTimer, Qt, Slot
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from src.bridge_app import catalog, xmp_sidecar, xmp_workflow
from src.bridge_app import transfer_progress


class _Recorder(QObject):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.events = []
        self.gui_thread_deliveries = []

    @Slot(object)
    def record(self, item):
        self.events.append(dict(item))
        self.gui_thread_deliveries.append(QThread.currentThread() == self.app.thread())


class _AcceptSummary:
    """Only substitutes the user's confirmation; the real worker still runs."""

    def __init__(self, *_args, **_kwargs):
        self.lines = list(_args[1]) if len(_args) > 1 else []

    def exec(self):
        return QDialog.DialogCode.Accepted

    def deleteLater(self):
        pass


class TransferProgressEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="transfer-engine-", dir=base))
        self.sources = self.root / "source"
        self.destination = self.root / "destination"
        self.sources.mkdir()
        self.destination.mkdir()
        self.photos = [self.sources / f"photo-{index}.jpg" for index in (1, 2)]
        for index, photo in enumerate(self.photos, start=1):
            photo.write_bytes(f"image-{index}-original".encode())
            photo.with_name(photo.name + ".xmp").write_bytes(xmp_sidecar.updated_packet(None, index + 1, f"label-{index}"))
        self.catalog_path = self.root / "state" / "ratings.json"
        self.legacy_path = self.root / "legacy.json"
        self.initial_catalog = {
            xmp_workflow.identity(photo): {"rating": index + 1, "label": f"local-{index}"}
            for index, photo in enumerate(self.photos, start=1)
        }
        catalog.atomic_bytes(self.catalog_path, json.dumps(self.initial_catalog, ensure_ascii=False).encode("utf-8"))
        self.original_catalog = self.catalog_path.read_bytes()
        self.source_bytes = {path: path.read_bytes() for photo in self.photos for path in (photo, photo.with_name(photo.name + ".xmp"))}

    def plan(self, operation: str):
        return xmp_workflow.preview_file_operation(
            operation, self.photos, self.catalog_path, self.legacy_path, destination=self.destination,
        )

    def test_copy_reports_each_photo_and_xmp_and_commits_catalog_only_after_pairs(self):
        plan = self.plan("copy")
        events = []
        snapshot = xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
        targets = [target for _, target in plan.pairs]
        self.assertEqual(len(targets), 4)
        self.assertEqual([event["event"] for event in events if event["event"] == "pair_started"].__len__(), 4)
        completed = [event for event in events if event["event"] == "pair_completed"]
        self.assertEqual([event["completed"] for event in completed], [1, 2, 3, 4])
        self.assertEqual([event["index"] for event in completed], [1, 2, 3, 4])
        self.assertEqual([Path(event["source"]).name for event in completed], [path.name for path, _ in plan.pairs])
        self.assertEqual([Path(event["target"]).name for event in completed], [path.name for _, path in plan.pairs])
        names = [event["event"] for event in events]
        last_pair_completed = max(index for index, name in enumerate(names) if name == "pair_completed")
        self.assertLess(last_pair_completed, names.index("catalog_commit_started"))
        self.assertLess(names.index("catalog_commit_started"), names.index("catalog_commit_completed"))
        self.assertEqual(names[-1], "catalog_commit_completed")
        for source, target in plan.pairs:
            self.assertTrue(source.exists())
            self.assertEqual(target.read_bytes(), self.source_bytes[source])
        for photo in self.photos:
            target = self.destination / photo.name
            self.assertEqual(xmp_workflow.sidecar_for(target), target.with_name(target.name + ".xmp"))
            self.assertEqual(snapshot.data[xmp_workflow.identity(target)], self.initial_catalog[xmp_workflow.identity(photo)])
        self.assertEqual(catalog.load_catalog(self.catalog_path, self.legacy_path).data, snapshot.data)

    def test_move_transfers_photos_sidecars_and_catalog_identity(self):
        plan = self.plan("move")
        events = []
        snapshot = xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
        self.assertEqual(len([event for event in events if event["event"] == "pair_completed"]), 4)
        for source, target in plan.pairs:
            self.assertFalse(source.exists())
            self.assertEqual(target.read_bytes(), self.source_bytes[source])
        for photo in self.photos:
            target = self.destination / photo.name
            self.assertEqual(xmp_workflow.sidecar_for(target), target.with_name(target.name + ".xmp"))
            self.assertNotIn(xmp_workflow.identity(photo), snapshot.data)
            self.assertEqual(snapshot.data[xmp_workflow.identity(target)], self.initial_catalog[xmp_workflow.identity(photo)])

    def test_progress_observer_exceptions_never_break_copy_transaction(self):
        plan = self.plan("copy")
        seen = []

        def broken_observer(event):
            seen.append(event["event"])
            raise RuntimeError("progress listener is broken")

        result = xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=broken_observer)
        self.assertIn("catalog_commit_completed", seen)
        self.assertEqual(len([target for _, target in plan.pairs if target.exists()]), 4)
        self.assertTrue(result.data)

    def test_second_pair_failure_rolls_back_completed_move_pairs_and_keeps_catalog(self):
        plan = self.plan("move")
        original = xmp_workflow.move_exclusive
        failing_source = self.photos[1]
        events = []

        def fail_second_photo(source: Path, target: Path, progress=None):
            if source == failing_source:
                raise OSError(f"injected second-photo failure: {source}")
            return original(source, target, progress)

        with patch.object(xmp_workflow, "move_exclusive", side_effect=fail_second_photo):
            with self.assertRaises(xmp_workflow.XmpError) as caught:
                xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
        self.assertIn(str(failing_source), str(caught.exception))
        self.assertIn("rollback_started", [event["event"] for event in events])
        self.assertEqual(len([event for event in events if event["event"] == "rollback_pair_completed"]), 2)
        for path, content in self.source_bytes.items():
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), content)
            self.assertFalse((self.destination / path.name).exists())
        self.assertEqual(self.catalog_path.read_bytes(), self.original_catalog)

    def test_catalog_commit_failure_rolls_back_files_and_is_never_reported_as_success(self):
        plan = self.plan("move")
        events = []
        with patch.object(catalog.CatalogTransaction, "commit", side_effect=OSError("injected catalog commit failure")):
            with self.assertRaises(xmp_workflow.XmpError) as caught:
                xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
        names = [event["event"] for event in events]
        self.assertIn("catalog_commit_started", names)
        self.assertNotIn("catalog_commit_completed", names)
        self.assertIn("rollback_completed", names)
        self.assertIn("injected catalog commit failure", str(caught.exception))
        self.assertEqual(names[-1], "rollback_completed")
        self.assertEqual(len([event for event in events if event["event"] == "rollback_pair_completed"]), 4)
        for path, content in self.source_bytes.items():
            self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), content)
            self.assertFalse((self.destination / path.name).exists())
        self.assertEqual(self.catalog_path.read_bytes(), self.original_catalog)

    def test_rollback_failure_is_explicit_with_paths_and_does_not_claim_full_recovery(self):
        plan = self.plan("move")
        original = xmp_workflow.move_exclusive
        sidecar = self.photos[0].with_name(self.photos[0].name + ".xmp")
        target_photo = self.destination / self.photos[0].name

        def fail_forward_and_rollback(source: Path, target: Path, progress=None):
            if source == sidecar:
                raise OSError(f"injected source failure: {source}")
            if source == target_photo and target == self.photos[0]:
                raise OSError(f"injected rollback failure: {source}")
            return original(source, target, progress)

        events = []
        with patch.object(xmp_workflow, "move_exclusive", side_effect=fail_forward_and_rollback):
            with self.assertRaises(xmp_workflow.XmpError) as caught:
                xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path, progress=events.append)
        message = str(caught.exception)
        self.assertIn("部分回復失敗", message)
        self.assertIn(str(self.photos[0]), message)
        self.assertIn(str(target_photo), message)
        self.assertEqual(len([event for event in events if event["event"] == "rollback_pair_failed"]), 1)
        self.assertFalse(self.photos[0].exists())
        self.assertTrue(target_photo.exists())  # The report accurately retains the incomplete rollback state.
        self.assertEqual(self.catalog_path.read_bytes(), self.original_catalog)

    def test_worker_plan_confirmation_uses_same_guards_after_source_changes(self):
        worker = transfer_progress.TransferWorker("move", [self.photos[0]], self.destination, self.catalog_path, self.legacy_path)
        changed = b"external change made while confirmation was open"
        recorder = _Recorder(self.app)

        @Slot(object)
        def handle(event):
            recorder.record(event)
            if event.get("event") == "plan_ready":
                self.photos[0].write_bytes(changed)
                worker.approve_plan(True)

        worker.progress.connect(handle)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        worker.start()
        timeout.start(10000)
        loop.exec()
        timeout.stop()
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertTrue(worker.error)
        self.assertIn("來源或目的地在確認後改變", worker.error)
        self.assertEqual(self.photos[0].read_bytes(), changed)
        self.assertFalse((self.destination / self.photos[0].name).exists())
        self.assertFalse((self.destination / (self.photos[0].name + ".xmp")).exists())
        self.assertEqual(self.catalog_path.read_bytes(), self.original_catalog)
        events = [item["event"] for item in recorder.events]
        self.assertIn("plan_ready", events)
        self.assertIn("operation_failed", events)
        self.assertNotIn("operation_committed", events)
        self.assertTrue(all(recorder.gui_thread_deliveries))

    def test_rejecting_xmp_confirmation_finishes_worker_without_mutation(self):
        worker = transfer_progress.TransferWorker("move", [self.photos[0]], self.destination, self.catalog_path, self.legacy_path)
        recorder = _Recorder(self.app)

        @Slot(object)
        def handle(event):
            recorder.record(event)
            if event.get("event") == "plan_ready":
                worker.approve_plan(False)

        worker.progress.connect(handle)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        worker.start()
        timeout.start(10000)
        loop.exec()
        timeout.stop()
        self.assertTrue(worker.wait(5000))
        self.app.processEvents()
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertIsNone(worker.snapshot)
        self.assertTrue(self.photos[0].exists())
        self.assertTrue(self.photos[0].with_name(self.photos[0].name + ".xmp").exists())
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertEqual(self.catalog_path.read_bytes(), self.original_catalog)
        events = [item["event"] for item in recorder.events]
        self.assertIn("operation_cancelled", events)
        self.assertNotIn("operation_committed", events)
        self.assertTrue(all(recorder.gui_thread_deliveries))

    def test_real_progress_dialog_keeps_gui_alive_blocks_escape_and_waits_for_commit(self):
        dialog = transfer_progress.TransferProgressDialog("copy", self.photos, self.destination, self.catalog_path, self.legacy_path)
        recorder = _Recorder(self.app)
        dialog.worker.progress.connect(recorder.record)
        original_copy = xmp_workflow.copy_exclusive
        original_commit = catalog.CatalogTransaction.commit
        commit_entered = threading.Event()

        def slow_copy(source, target, progress=None, *, control=None):
            time.sleep(0.035)
            return original_copy(source, target, progress, control=control)

        def slow_commit(session):
            commit_entered.set()
            time.sleep(0.3)
            return original_commit(session)

        heartbeat = {
            "count": 0, "cancel_attempted": False, "cancel_ignored": False,
            "accept_ignored": False, "done_ignored": False, "full_before_commit": False,
        }
        timer = QTimer(dialog)
        timer.setInterval(10)

        def tick():
            heartbeat["count"] += 1
            if dialog.worker.isRunning() and not heartbeat["cancel_attempted"]:
                heartbeat["cancel_attempted"] = True
                QTest.keyClick(dialog, Qt.Key.Key_Escape)
                dialog.close()
                heartbeat["cancel_ignored"] = dialog.isVisible() and dialog.worker.isRunning() and not dialog.worker.cancelled
                dialog.accept()
                heartbeat["accept_ignored"] = dialog.isVisible() and dialog.worker.isRunning()
                dialog.done(QDialog.DialogCode.Accepted)
                heartbeat["done_ignored"] = dialog.isVisible() and dialog.worker.isRunning()
            if commit_entered.is_set() and not dialog._result_ready:
                heartbeat["full_before_commit"] = (
                    dialog.progress_bar.value() == dialog.progress_bar.maximum()
                    and "完成" not in dialog.windowTitle()
                    and "儲存" in dialog.stage_label.text()
                )
            if dialog._result_ready:
                timer.stop()
                dialog.accept()

        timer.timeout.connect(tick)
        timer.start()
        with patch.object(transfer_progress, "FileOperationSummaryDialog", _AcceptSummary), \
                patch.object(xmp_workflow, "copy_exclusive", side_effect=slow_copy), \
                patch.object(catalog.CatalogTransaction, "commit", new=slow_commit):
            dialog.start()
            result = dialog.exec()
        timer.stop()
        self.assertEqual(result, QDialog.DialogCode.Accepted)
        self.assertTrue(dialog.worker.wait(5000))
        self.assertGreaterEqual(heartbeat["count"], 5)
        self.assertTrue(heartbeat["cancel_attempted"])
        self.assertTrue(heartbeat["cancel_ignored"])
        self.assertTrue(heartbeat["accept_ignored"])
        self.assertTrue(heartbeat["done_ignored"])
        self.assertTrue(heartbeat["full_before_commit"])
        self.assertEqual(dialog.processed_count, 4)
        self.assertEqual(dialog.progress_bar.maximum(), 4)
        self.assertEqual(dialog.progress_bar.value(), 4)
        self.assertIsNotNone(dialog.snapshot)
        self.assertIsNone(dialog.error)
        self.assertEqual(dialog.windowTitle(), "複製完成")
        self.assertTrue(recorder.events)
        self.assertTrue(all(recorder.gui_thread_deliveries))
        for source, target in dialog.worker.plan.pairs:
            self.assertTrue(source.exists())
            self.assertEqual(target.read_bytes(), self.source_bytes[source])

    def test_real_progress_dialog_shows_injected_second_file_failure_and_rollback(self):
        dialog = transfer_progress.TransferProgressDialog("copy", self.photos, self.destination, self.catalog_path, self.legacy_path)
        original_copy = xmp_workflow.copy_exclusive
        failing_source = self.photos[1]

        def fail_second_photo(source, target, progress=None, *, control=None):
            if source == failing_source:
                raise OSError(f"injected failure for {source}")
            return original_copy(source, target, progress, control=control)

        timer = QTimer(dialog)
        timer.setInterval(10)
        timer.timeout.connect(lambda: dialog.accept() if dialog._result_ready else None)
        timer.start()
        with patch.object(transfer_progress, "FileOperationSummaryDialog", _AcceptSummary), \
                patch.object(xmp_workflow, "copy_exclusive", side_effect=fail_second_photo):
            dialog.start()
            result = dialog.exec()
        timer.stop()
        self.assertEqual(result, QDialog.DialogCode.Accepted)
        self.assertTrue(dialog.worker.wait(5000))
        self.assertIsNone(dialog.snapshot)
        self.assertIn("injected failure", dialog.error)
        self.assertIn(failing_source.name, dialog.current_label.text())
        self.assertIn(str(failing_source), dialog.details.toPlainText())
        self.assertIn("已處理 2/4 項", dialog.count_label.text())
        self.assertEqual(dialog.progress_bar.value(), 2)
        for source, target in dialog.worker.plan.pairs:
            self.assertTrue(source.exists())
            self.assertFalse(target.exists())
        self.assertEqual(self.catalog_path.read_bytes(), self.original_catalog)


if __name__ == "__main__":
    unittest.main()
