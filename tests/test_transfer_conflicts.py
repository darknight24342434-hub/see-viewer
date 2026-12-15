"""Conflict decisions for grouped photo/XMP copy and move operations."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from src.bridge_app import catalog, transfer_progress, xmp_sidecar, xmp_workflow
from src.bridge_app.file_operation_dialogs import FileConflictDialog


class TransferConflictTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="transfer-conflict-", dir=base))
        self.source = self.root / "source"
        self.destination = self.root / "destination"
        self.source.mkdir()
        self.destination.mkdir()
        self.catalog_path = self.root / "state" / "ratings.json"
        self.legacy_path = self.root / "legacy" / "ratings.json"
        catalog.atomic_bytes(self.catalog_path, b"{}")

    @staticmethod
    def sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def rating(path: Path, value: int, label: str = "") -> dict:
        return {xmp_workflow.identity(path): {"rating": value, "label": label}}

    def set_catalog(self, data: dict) -> bytes:
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        catalog.atomic_bytes(self.catalog_path, raw)
        return raw

    def preview(self, operation: str, sources: list[Path], decisions):
        calls = []

        def resolve(conflict):
            calls.append(conflict)
            result = decisions(conflict, len(calls)) if callable(decisions) else decisions
            return result

        plan = xmp_workflow.preview_file_operation(
            operation, sources, self.catalog_path, self.legacy_path,
            destination=self.destination, conflict_resolver=resolve,
        )
        return plan, calls

    def decide(self, action: str, apply_all: bool = False):
        return xmp_workflow.ConflictDecision(action=action, apply_all=apply_all)

    def test_skip_leaves_source_destination_sidecar_and_catalog_unchanged(self):
        source = self.source / "scene.jpg"
        target = self.destination / source.name
        source.write_bytes(b"new source")
        target.write_bytes(b"existing destination")
        sidecar = source.with_name(source.name + ".xmp")
        target_sidecar = target.with_name(target.name + ".xmp")
        sidecar.write_bytes(xmp_sidecar.updated_packet(None, 4, "source"))
        target_sidecar.write_bytes(xmp_sidecar.updated_packet(None, 2, "destination"))
        initial_catalog = self.set_catalog({**self.rating(source, 4, "src"), **self.rating(target, 2, "dst")})

        plan, prompts = self.preview("copy", [source], self.decide("skip"))
        result = xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)

        self.assertEqual(len(prompts), 1)
        self.assertEqual(plan.skipped_photos, [source])
        self.assertEqual(source.read_bytes(), b"new source")
        self.assertEqual(target.read_bytes(), b"existing destination")
        self.assertEqual(sidecar.read_bytes(), xmp_sidecar.updated_packet(None, 4, "source"))
        self.assertEqual(target_sidecar.read_bytes(), xmp_sidecar.updated_packet(None, 2, "destination"))
        self.assertEqual(self.catalog_path.read_bytes(), initial_catalog)
        self.assertEqual(result.data, json.loads(initial_catalog))

    def test_keep_both_allocates_free_photo_and_xmp_names_and_copies_rating(self):
        source = self.source / "scene.jpg"
        source.write_bytes(b"source image")
        source_xmp = source.with_name(source.name + ".xmp")
        source_xmp.write_bytes(xmp_sidecar.updated_packet(None, 5, "source"))
        collided = self.destination / source.name
        collided.write_bytes(b"existing image")
        collided.with_name(collided.name + ".xmp").write_bytes(xmp_sidecar.updated_packet(None, 1, "existing"))
        reserved = self.destination / "scene (2).jpg"
        reserved.write_bytes(b"already reserved")
        initial = self.set_catalog(self.rating(source, 5, "best"))

        plan, prompts = self.preview("copy", [source], self.decide("keep_both"))
        self.assertEqual(len(prompts), 1)
        self.assertEqual(len(plan.photos), 1)
        _, chosen = plan.photos[0]
        chosen_xmp = chosen.with_name(chosen.name + ".xmp")
        xmp_pairs = [(old, new) for old, new in plan.pairs if old == source_xmp]
        self.assertEqual(len(xmp_pairs), 1)
        self.assertEqual(xmp_pairs[0][1], chosen_xmp)
        self.assertNotEqual(chosen, collided)
        self.assertNotEqual(chosen, reserved)
        self.assertFalse(chosen.exists())

        result = xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)
        self.assertEqual(chosen.read_bytes(), b"source image")
        self.assertEqual(chosen_xmp.read_bytes(), source_xmp.read_bytes())
        self.assertEqual(collided.read_bytes(), b"existing image")
        self.assertEqual(reserved.read_bytes(), b"already reserved")
        self.assertEqual(result.data[xmp_workflow.identity(chosen)], {"rating": 5, "label": "best"})
        self.assertEqual(self.catalog_path.read_bytes() != initial, True)

    def test_keep_both_skips_candidate_whose_stem_xmp_would_share_with_sibling(self):
        source = self.source / "shared.jpg"
        source.write_bytes(b"source JPEG")
        source_xmp = source.with_suffix(".xmp")
        source_xmp.write_bytes(xmp_sidecar.updated_packet(None, 4, "stem sidecar"))
        (self.destination / source.name).write_bytes(b"existing JPEG")
        conflicting_sibling = self.destination / "shared (2).raw"
        conflicting_sibling.write_bytes(b"unrelated RAW")

        plan, _ = self.preview("copy", [source], self.decide("keep_both"))
        chosen = plan.photos[0][1]
        self.assertEqual(chosen.name, "shared (3).jpg")
        self.assertEqual(plan.associations[source], source_xmp)
        chosen_xmp = chosen.with_suffix(".xmp")
        self.assertEqual([(old, new) for old, new in plan.pairs if old == source_xmp], [(source_xmp, chosen_xmp)])

        xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)
        self.assertEqual(chosen.read_bytes(), b"source JPEG")
        self.assertEqual(chosen_xmp.read_bytes(), source_xmp.read_bytes())
        self.assertEqual(conflicting_sibling.read_bytes(), b"unrelated RAW")

    def test_replace_does_not_inherit_destination_xmp_or_rating(self):
        source = self.source / "portrait.jpg"
        target = self.destination / source.name
        source.write_bytes(b"replacement bytes")
        target.write_bytes(b"old bytes")
        target_xmp = target.with_name(target.name + ".xmp")
        target_xmp.write_bytes(xmp_sidecar.updated_packet(None, 1, "old"))
        before = self.set_catalog(self.rating(target, 1, "old rating"))

        plan, prompts = self.preview("copy", [source], self.decide("replace"))
        self.assertTrue(prompts[0].replace_allowed)
        xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)

        self.assertEqual(source.read_bytes(), b"replacement bytes")
        self.assertEqual(target.read_bytes(), b"replacement bytes")
        self.assertFalse(target_xmp.exists())
        self.assertNotIn(xmp_workflow.identity(target), catalog.load_catalog(self.catalog_path, self.legacy_path).data)
        self.assertNotEqual(self.catalog_path.read_bytes(), before)

    def test_replace_commit_failure_restores_source_destination_xmp_and_catalog(self):
        source = self.source / "frame.jpg"
        target = self.destination / source.name
        source.write_bytes(b"new photo")
        target.write_bytes(b"old photo")
        source_xmp = source.with_suffix(".xmp")
        target_xmp = target.with_suffix(".xmp")
        source_xmp.write_bytes(xmp_sidecar.updated_packet(None, 5, "new"))
        target_xmp.write_bytes(xmp_sidecar.updated_packet(None, 1, "old"))
        before_catalog = self.set_catalog({**self.rating(source, 5, "new"), **self.rating(target, 1, "old")})
        before = (source.read_bytes(), source_xmp.read_bytes(), target.read_bytes(), target_xmp.read_bytes())
        plan, _ = self.preview("move", [source], self.decide("replace"))

        with patch.object(catalog.CatalogTransaction, "commit", side_effect=OSError("injected catalog commit failure")):
            with self.assertRaises(xmp_workflow.XmpError):
                xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)

        self.assertEqual((source.read_bytes(), source_xmp.read_bytes(), target.read_bytes(), target_xmp.read_bytes()), before)
        self.assertEqual(self.catalog_path.read_bytes(), before_catalog)

    def test_replace_mixed_sidecar_conventions_publishes_source_xmp_and_removes_old_name(self):
        source = self.source / "mixed.jpg"
        target = self.destination / source.name
        source.write_bytes(b"new")
        target.write_bytes(b"old")
        source_xmp = source.with_name(source.name + ".xmp")
        target_xmp = target.with_suffix(".xmp")
        source_xmp.write_bytes(xmp_sidecar.updated_packet(None, 4, "source"))
        target_xmp.write_bytes(xmp_sidecar.updated_packet(None, 1, "destination"))

        plan, prompts = self.preview("copy", [source], self.decide("replace"))
        self.assertEqual(prompts[0].source_sidecar, source_xmp)
        self.assertEqual(prompts[0].target_sidecar, target_xmp)
        self.assertTrue(prompts[0].replace_allowed)
        xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)

        published_xmp = target.with_name(target.name + ".xmp")
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(published_xmp.read_bytes(), source_xmp.read_bytes())
        self.assertFalse(target_xmp.exists())
        self.assertEqual(xmp_sidecar.sidecar_for(target), published_xmp)

    def test_replace_cancel_before_commit_restores_source_old_destination_and_sidecar(self):
        source = self.source / "cancel.jpg"
        target = self.destination / source.name
        source.write_bytes(b"new photo")
        target.write_bytes(b"old photo")
        source_xmp = source.with_name(source.name + ".xmp")
        target_xmp = target.with_name(target.name + ".xmp")
        source_xmp.write_bytes(xmp_sidecar.updated_packet(None, 5, "new"))
        target_xmp.write_bytes(xmp_sidecar.updated_packet(None, 1, "old"))
        before_catalog = self.set_catalog({**self.rating(source, 5, "new"), **self.rating(target, 1, "old")})
        before = (source.read_bytes(), source_xmp.read_bytes(), target.read_bytes(), target_xmp.read_bytes())
        plan, _ = self.preview("copy", [source], self.decide("replace"))
        control = xmp_workflow.TransferControl()
        events = []

        def cancel_after_photo(event):
            events.append(event)
            if event.get("event") == "pair_completed" and event.get("completed") == 1:
                self.assertTrue(control.cancel())

        with self.assertRaises(xmp_workflow.TransferCancelled):
            xmp_workflow.apply_file_operation(
                plan, self.catalog_path, self.legacy_path,
                progress=cancel_after_photo, control=control,
            )

        self.assertEqual((source.read_bytes(), source_xmp.read_bytes(), target.read_bytes(), target_xmp.read_bytes()), before)
        self.assertEqual(self.catalog_path.read_bytes(), before_catalog)
        self.assertTrue(any(item.get("event") == "rollback_completed" for item in events))

    def test_replace_backup_cleanup_failure_keeps_committed_result_and_reports_recovery_path(self):
        source = self.source / "cleanup.jpg"
        target = self.destination / source.name
        source.write_bytes(b"new committed photo")
        target.write_bytes(b"old destination photo")
        before_catalog = self.set_catalog(self.rating(target, 1, "old"))
        plan, _ = self.preview("copy", [source], self.decide("replace"))
        events = []
        original_unlink = Path.unlink

        def fail_backup_unlink(path, *args, **kwargs):
            if path.suffix == ".bak":
                raise PermissionError("injected backup cleanup failure")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_backup_unlink):
            result = xmp_workflow.apply_file_operation(
                plan, self.catalog_path, self.legacy_path, progress=events.append,
            )

        warnings = [item for item in events if item.get("event") == "replacement_cleanup_warning"]
        self.assertEqual(len(warnings), 1)
        backup_paths = [Path(value.split("：", 1)[0]) for value in warnings[0]["paths"]]
        self.assertTrue(backup_paths and all(path.exists() for path in backup_paths))
        self.assertEqual(target.read_bytes(), b"new committed photo")
        self.assertEqual(source.read_bytes(), b"new committed photo")
        self.assertNotEqual(result.data, json.loads(before_catalog))
        self.assertFalse(any(item.get("event") == "rollback_started" for item in events))

    def test_replace_rechecks_destination_stamp_and_preserves_external_change(self):
        source = self.source / "race.jpg"
        target = self.destination / source.name
        source.write_bytes(b"source")
        target.write_bytes(b"old")
        plan, _ = self.preview("copy", [source], self.decide("replace"))
        target.write_bytes(b"external writer changed this")

        with self.assertRaises(xmp_workflow.XmpError):
            xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)
        self.assertEqual(source.read_bytes(), b"source")
        self.assertEqual(target.read_bytes(), b"external writer changed this")

    def test_apply_all_keep_both_is_limited_to_current_batch_and_reserves_names(self):
        source_a = self.source / "A" / "same.jpg"
        source_b = self.source / "B" / "same.jpg"
        source_a.parent.mkdir()
        source_b.parent.mkdir()
        source_a.write_bytes(b"A")
        source_b.write_bytes(b"B")
        (self.destination / "same.jpg").write_bytes(b"existing")
        calls = []

        def decisions(conflict, index):
            calls.append(conflict)
            return self.decide("keep_both", apply_all=(index == 1))

        plan, prompts = self.preview("copy", [source_a, source_b], decisions)
        targets = [target for _, target in plan.photos]
        self.assertEqual(len(prompts), 1, "apply-all should answer compatible later collisions in this batch")
        self.assertEqual(len(set(targets)), 2)
        self.assertTrue(all(target.name != "same.jpg" for target in targets))
        self.assertTrue(all(not target.exists() for target in targets))
        xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)
        self.assertEqual([target.read_bytes() for target in targets], [b"A", b"B"])
        self.assertEqual(len({target.name for target in targets}), 2)
        self.assertTrue(all(target.stem.startswith("same (") for target in targets))

        later = self.source / "C" / "same.jpg"
        later.parent.mkdir()
        later.write_bytes(b"later operation")
        later_prompts = []
        next_plan, _ = self.preview("copy", [later], lambda conflict, _: (
            later_prompts.append(conflict) or self.decide("skip")
        ))
        self.assertEqual(len(later_prompts), 1, "apply-all must not persist into a later operation")
        self.assertEqual(next_plan.skipped_photos, [later])

    def test_apply_all_skip_skips_only_conflicts_and_leaves_unconflicted_source_copyable(self):
        collided_a = self.source / "A" / "same.jpg"
        collided_b = self.source / "B" / "same.jpg"
        nonconflict = self.source / "other.jpg"
        collided_a.parent.mkdir()
        collided_b.parent.mkdir()
        collided_a.write_bytes(b"skip A")
        collided_b.write_bytes(b"skip B")
        nonconflict.write_bytes(b"copy")
        (self.destination / "same.jpg").write_bytes(b"keep existing")
        plan, prompts = self.preview("copy", [collided_a, collided_b, nonconflict], self.decide("skip", apply_all=True))

        xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(plan.skipped_photos, [collided_a, collided_b])
        self.assertEqual((self.destination / "same.jpg").read_bytes(), b"keep existing")
        self.assertEqual((self.destination / "other.jpg").read_bytes(), b"copy")
        self.assertTrue(collided_a.exists())
        self.assertTrue(collided_b.exists())

    def test_apply_all_replace_reprompts_when_later_conflict_is_not_replaceable(self):
        source_a = self.source / "A" / "same.jpg"
        source_b = self.source / "B" / "same.jpg"
        source_a.parent.mkdir()
        source_b.parent.mkdir()
        source_a.write_bytes(b"first source")
        source_b.write_bytes(b"second source")
        target = self.destination / "same.jpg"
        target.write_bytes(b"existing")
        prompts = []

        def decisions(conflict, index):
            prompts.append(conflict)
            return self.decide("replace", apply_all=True) if index == 1 else self.decide("skip")

        plan, _ = self.preview("copy", [source_a, source_b], decisions)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[0].replace_allowed)
        self.assertFalse(prompts[1].replace_allowed)
        self.assertEqual(plan.photos, [(source_a, target)])
        self.assertEqual(plan.skipped_photos, [source_b])

    def test_replace_is_refused_for_directory_symlink_hardlink_and_source_alias(self):
        source = self.source / "asset.jpg"
        source.write_bytes(b"source")
        plan, _ = self.preview("copy", [source], self.decide("replace"))
        # A target that changes into a directory after the prompt must never be replaced.
        target = self.destination / source.name
        target.mkdir()
        with self.assertRaises(xmp_workflow.XmpError):
            xmp_workflow.apply_file_operation(plan, self.catalog_path, self.legacy_path)
        self.assertTrue(target.is_dir())
        self.assertEqual(source.read_bytes(), b"source")

        target.rmdir()
        target.write_bytes(b"occupied")
        alias = self.destination / "hardlink.jpg"
        try:
            os.link(target, alias)
        except OSError as exc:
            self.skipTest(f"hardlink fixture unavailable: {exc}")
        with self.assertRaises(xmp_workflow.XmpError):
            self.preview("copy", [source], self.decide("replace"))
        self.assertEqual(target.read_bytes(), b"occupied")
        self.assertEqual(alias.read_bytes(), b"occupied")

    def test_replace_refuses_symlink_and_source_path_alias(self):
        source = self.source / "alias.jpg"
        source.write_bytes(b"source")
        # Copying into the source directory makes the destination the source itself.
        with self.assertRaises(xmp_workflow.XmpError):
            xmp_workflow.preview_file_operation(
                "copy", [source], self.catalog_path, self.legacy_path,
                destination=self.source,
                conflict_resolver=lambda conflict: self.decide("replace"),
            )
        self.assertEqual(source.read_bytes(), b"source")

        external = self.root / "external.jpg"
        external.write_bytes(b"external target")
        link = self.destination / source.name
        try:
            link.symlink_to(external)
        except OSError as exc:
            self.skipTest(f"symlink fixture unavailable: {exc}")
        with self.assertRaises(xmp_workflow.XmpError):
            self.preview("copy", [source], self.decide("replace"))
        self.assertTrue(link.is_symlink())
        self.assertEqual(external.read_bytes(), b"external target")

    def test_symlink_guard_is_exercised_even_when_windows_privilege_is_unavailable(self):
        source = self.source / "guard.jpg"
        target = self.destination / source.name
        source.write_bytes(b"source")
        target.write_bytes(b"destination")
        observed = []
        original_is_symlink = Path.is_symlink

        def report_symlink_for_target(path):
            if path == target:
                return True
            return original_is_symlink(path)

        with patch.object(Path, "is_symlink", report_symlink_for_target):
            plan, prompts = self.preview(
                "copy", [source],
                lambda conflict, _: (observed.append(conflict) or self.decide("skip")),
            )

        self.assertEqual(len(prompts), 1)
        self.assertFalse(observed[0].replace_allowed)
        self.assertIn("連結", observed[0].replace_reason)
        self.assertEqual(plan.skipped_photos, [source])

    def test_cancel_while_worker_waits_for_conflict_decision_finishes_without_mutation(self):
        source = self.source / "waiting.jpg"
        target = self.destination / source.name
        source.write_bytes(b"source")
        target.write_bytes(b"destination")
        before_catalog = self.catalog_path.read_bytes()
        prompt = threading.Event()
        worker = transfer_progress.TransferWorker(
            "copy", [source], self.destination, self.catalog_path, self.legacy_path
        )

        def on_progress(event):
            if event.get("event") == "file_conflict":
                prompt.set()

        worker.progress.connect(on_progress)
        worker.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not prompt.is_set():
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(prompt.is_set(), "worker did not expose the collision prompt")
        self.assertTrue(worker.cancel())
        self.assertTrue(worker.wait(5000), "cancelling the conflict wait must wake the worker")
        self.assertTrue(worker.cancelled)
        self.assertIsNone(worker.error)
        self.assertEqual(source.read_bytes(), b"source")
        self.assertEqual(target.read_bytes(), b"destination")
        self.assertEqual(self.catalog_path.read_bytes(), before_catalog)

    def test_conflict_dialog_uses_literal_path_text_and_returns_apply_all_choice(self):
        root = Path(tempfile.gettempdir()) / "see-viewer-tests"
        root.mkdir(parents=True, exist_ok=True)
        source = root / "source.jpg"
        target = root / "destination.jpg"
        conflict = xmp_workflow.FileConflict(
            source, target, None, None, True, None, {},
        )
        dialog = FileConflictDialog(conflict)
        try:
            self.assertIn(source.name, dialog.conflict_list.item(0).text())
            self.assertEqual(dialog.conflict_list.item(0).data(256), str(source))
            self.assertEqual(dialog.conflict_list.item(0).toolTip(), str(source))
            dialog.apply_all.setChecked(True)
            dialog.keep_both_button.click()
            self.assertEqual(dialog.decision.action, "keep_both")
            self.assertTrue(dialog.decision.apply_all)
        finally:
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
