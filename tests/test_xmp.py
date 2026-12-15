"""Catalog and XMP behavioral tests with temporary fixtures."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.dom import Node

from PIL import Image, PngImagePlugin
from src.bridge_app import catalog as c, xmp_sidecar as x, xmp_workflow as w


def packet(attributes: str = 'xmp:Rating="4" xmp:Label="自訂 中文"', children: str = "") -> bytes:
    return (f'<?xpacket begin="test"?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{x.RDF_NS}">'
            f'<rdf:Description rdf:about="" xmlns:xmp="{x.XMP_NS}" xmlns:acdsee="{x.ACDSEE_NS}" {attributes}>'
            f'{children}</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode("utf-8")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="see-xmp-", dir=tempfile.gettempdir()))
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.destination = self.root / "destination"
        self.destination.mkdir()
        self.photo = self.assets / "photo.jpg"
        Image.new("RGB", (5, 3), "red").save(self.photo)
        self.sidecar = self.photo.with_name(self.photo.name + ".xmp")
        self.catalog = self.root / "data" / ".bridge_state" / "ratings.json"
        self.legacy = self.root / "legacy.json"
        self.key = w.identity(self.photo)

    def seed(self, record=None, extra=None):
        data = {self.key: record if record is not None else {"rating": 2, "label": "local"}}
        data.update(extra or {})
        c.atomic_bytes(self.catalog, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        return data


class PacketTests(unittest.TestCase):
    def test_integer_ratings_rejected_and_chinese_labels(self):
        for value in (-1, 0, 1, 5):
            self.assertEqual(x.parse_packet(packet(f'xmp:Rating="{value}" xmp:Label="拒絕 中文 &lt;tag&gt;"')).fields(),
                             {"rating": value, "label": "拒絕 中文 <tag>"})
        for value in ("2.5", "-0.5", "6", "-2", "NaN", "Infinity", "bad"):
            with self.subTest(value=value), self.assertRaises(x.XmpError):
                x.parse_packet(packet(f'xmp:Rating="{value}"'))

    def test_verified_private_namespace_conflicts_and_duplicates(self):
        self.assertEqual(x.parse_packet(packet('acdsee:rating="3"')).fields(), {"rating": 3})
        self.assertEqual(x.parse_packet(packet('xmp:Rating="3" acdsee:rating="3"')).rating, 3)
        with self.assertRaises(x.XmpError):
            x.parse_packet(packet('xmp:Rating="3" acdsee:rating="4"'))
        with self.assertRaises(x.XmpError):
            x.parse_packet(packet('xmp:Rating="3"', '<xmp:Rating>3</xmp:Rating>'))
        wrong = packet('acdsee:rating="3"').replace(x.ACDSEE_NS.encode(), b"https://wrong.example/")
        self.assertEqual(x.parse_packet(wrong).fields(), {})

    def test_structured_scalar_and_multiple_subjects_refused(self):
        for attr in ('rdf:resource="urn:value"', 'rdf:parseType="Resource"', 'rdf:nodeID="value"', 'rdf:datatype="urn:type"'):
            with self.subTest(attr=attr), self.assertRaises(x.XmpError):
                x.parse_packet(packet("", f'<xmp:Label {attr}/>'))
        with self.assertRaises(x.XmpError):
            x.parse_packet(packet("", '<xmp:Label><rdf:Bag/></xmp:Label>'))
        raw = packet().replace(b'</rdf:RDF>', b'<rdf:Description rdf:about="different"/></rdf:RDF>')
        with self.assertRaises(x.XmpError):
            x.parse_packet(raw)
        with self.assertRaises(x.XmpError):
            x.parse_packet(packet().replace(b'rdf:about=""', b'rdf:nodeID="other"'))

    def test_unknown_namespaces_values_comments_pi_preserved_and_private_updated(self):
        raw = packet('xmp:Rating="4" acdsee:rating="4" xmlns:q="urn:original" q:Kind="q:Photo"',
                     '<!--keep--><?vendor keep?><q:Unknown q:value="q:Photo"><q:Child>中文</q:Child></q:Unknown><xmp:Label>old<!--label-comment--></xmp:Label>')
        out = x.updated_packet(raw, 5, '新 & <label>')
        parsed = x.parse_packet(out)
        self.assertEqual(parsed.fields(), {"rating": 5, "label": '新 & <label>'})
        self.assertEqual(parsed.references(x.ACDSEE_NS, "rating")[0].value, "5")
        unknown = parsed.document.getElementsByTagNameNS("urn:original", "Unknown")[0]
        self.assertEqual(unknown.getAttributeNS("urn:original", "value"), "q:Photo")
        self.assertEqual(unknown.lookupNamespaceURI("q") if hasattr(unknown, "lookupNamespaceURI") else parsed.descriptions[0].getAttribute("xmlns:q"), "urn:original")
        for expected in (b"<!--keep-->", b"<!--label-comment-->", b"<?vendor keep?>", b"<?xpacket"):
            self.assertIn(expected, out)
        self.assertFalse(x.parse_packet(x.updated_packet(None, 3)).references(x.ACDSEE_NS, "rating"))

    def test_missing_fields_preserve_values_and_explicit_clear_is_real(self):
        self.assertEqual(x.parse_packet(x.updated_packet(packet(), rating=1)).fields(), {"rating": 1, "label": "自訂 中文"})
        self.assertEqual(x.parse_packet(x.updated_packet(packet(), label="only")).fields(), {"rating": 4, "label": "only"})
        self.assertEqual(x.parse_packet(x.updated_packet(packet(), 0, "")).fields(), {"rating": 0, "label": ""})

    def test_bounded_utf8_corrupt_dtd_and_encoded_dtd_rejected(self):
        dtd = b'<!DOCTYPE x [<!ENTITY value "4">]>' + packet()
        invalid = [b"<bad", dtd, dtd.decode().encode("utf-16"), b"x" * (x.MAX_XMP_BYTES + 1),
                   packet().replace(b'<?xpacket', b'<?xml version="1.0" encoding="ISO-8859-1"?><?xpacket', 1),
                   b"<a>" * 65 + b"</a>" * 65]
        for raw in invalid:
            with self.subTest(size=len(raw)), self.assertRaises(x.XmpError):
                x.parse_packet(raw)


class CatalogTests(Fixture):
    def test_delta_preserves_unknown_fields_and_exact_backup(self):
        original = self.seed({"rating": 2, "unknown": {"nested": [1, "中文"]}}, {"future": {"rating": "future-type"}, "schema": 7})
        before = self.catalog.read_bytes()
        snapshot = c.load_catalog(self.catalog, self.legacy)
        result = c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {self.key: {"label": "custom", "rating": -1}})
        self.assertEqual(result.data[self.key]["unknown"], original[self.key]["unknown"])
        self.assertEqual(result.data["future"], original["future"])
        self.assertEqual(result.data["schema"], 7)
        backups = list((self.catalog.parent / "backups" / "catalog").iterdir())
        self.assertEqual([p.read_bytes() for p in backups], [before])

    def test_real_external_change_stale_revision_is_refused(self):
        self.seed()
        snapshot = c.load_catalog(self.catalog, self.legacy)
        external = {self.key: {"rating": 5, "external": True}}
        self.catalog.write_text(json.dumps(external), encoding="utf-8")
        before = self.catalog.read_bytes()
        with self.assertRaises(c.CatalogConflict):
            c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {self.key: {"label": "stale"}})
        self.assertEqual(self.catalog.read_bytes(), before)

    def test_corrupt_duplicate_invalid_record_and_atomic_failure_preserve_bytes(self):
        for raw in (b"bad", b'[]', b'{"duplicate":1,"duplicate":2}', json.dumps({self.key: {"rating": 2.5}}).encode()):
            c.atomic_bytes(self.catalog, raw)
            with self.assertRaises(c.CatalogError):
                c.load_catalog(self.catalog, self.legacy)
            self.assertEqual(self.catalog.read_bytes(), raw)
        self.seed()
        snapshot = c.load_catalog(self.catalog, self.legacy)
        before = self.catalog.read_bytes()
        with patch.object(c.os, "replace", side_effect=PermissionError("locked")), self.assertRaises(c.CatalogError):
            c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {self.key: {"rating": 5}})
        self.assertEqual(self.catalog.read_bytes(), before)
        self.assertEqual(list(self.catalog.parent.glob("*.tmp")), [])

    def test_competing_os_lock_is_refused_and_released(self):
        snapshot = c.load_catalog(self.catalog, self.legacy)
        with c.catalog_lock(self.catalog):
            with self.assertRaises(c.CatalogConflict):
                c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {self.key: {"rating": 1}})
        self.assertEqual(c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {self.key: {"rating": 1}}).data[self.key]["rating"], 1)

    def test_legacy_fallback_changes_are_backed_up_without_legacy_write(self):
        self.legacy.write_bytes(json.dumps({self.key: {"rating": 4}}).encode())
        before = self.legacy.read_bytes()
        snapshot = c.load_catalog(self.catalog, self.legacy)
        c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {self.key: {"label": "新"}})
        self.assertEqual(self.legacy.read_bytes(), before)
        self.assertEqual(c.load_catalog(self.catalog, self.legacy).data[self.key], {"rating": 4, "label": "新"})


class XmpWorkflowTests(Fixture):
    def test_preview_has_no_writes_import_merges_export_backup_exact_and_photo_untouched(self):
        self.seed({"rating": 2, "future": [1, 2]})
        self.sidecar.write_bytes(packet())
        original_photo, original_xmp, original_catalog = self.photo.read_bytes(), self.sidecar.read_bytes(), self.catalog.read_bytes()
        plan = w.preview_import([self.photo], self.catalog, self.legacy)
        self.assertEqual(self.catalog.read_bytes(), original_catalog)
        self.assertIn("→", plan.summary[0])
        imported = w.apply_import(plan, self.catalog, self.legacy)
        self.assertEqual(imported.data[self.key], {"rating": 4, "label": "自訂 中文", "future": [1, 2]})
        c.patch_catalog(self.catalog, self.legacy, imported.revision, {self.key: {"rating": -1}})
        export = w.preview_export([self.photo], self.catalog, self.legacy)
        self.assertEqual(self.sidecar.read_bytes(), original_xmp)
        backups = w.apply_export(export, self.catalog, self.legacy)
        self.assertEqual([p.read_bytes() for p in backups], [original_xmp])
        self.assertEqual(x.parse_packet(self.sidecar.read_bytes()).fields(), {"rating": -1, "label": "自訂 中文"})
        self.assertEqual(self.photo.read_bytes(), original_photo)

    def test_no_local_fields_refuses_and_rating_only_preserves_existing_label(self):
        self.sidecar.write_bytes(packet())
        for record in (None, {}, {"unknown": "keep"}):
            if record is not None:
                self.seed(record)
            with self.assertRaises(x.XmpError):
                w.preview_export([self.photo], self.catalog, self.legacy)
        self.seed({"rating": 0})
        w.apply_export(w.preview_export([self.photo], self.catalog, self.legacy), self.catalog, self.legacy)
        self.assertEqual(x.parse_packet(self.sidecar.read_bytes()).fields(), {"rating": 0, "label": "自訂 中文"})

    def test_new_export_is_qualified_and_external_sidecar_change_aborts(self):
        self.seed()
        plan = w.preview_export([self.photo], self.catalog, self.legacy)
        self.assertEqual(list(plan.writes), [self.sidecar])
        self.sidecar.write_bytes(packet('xmp:Rating="5"'))
        before = self.sidecar.read_bytes()
        with self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertEqual(self.sidecar.read_bytes(), before)

    def test_external_catalog_change_blocks_import_and_export_before_writes(self):
        self.seed()
        self.sidecar.write_bytes(packet())
        for preview, apply in ((w.preview_import, w.apply_import), (w.preview_export, w.apply_export)):
            plan = preview([self.photo], self.catalog, self.legacy)
            raw = self.sidecar.read_bytes()
            data = c.load_catalog(self.catalog).data
            data["external"] = data.get("external", 0) + 1
            self.catalog.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(c.CatalogConflict):
                apply(plan, self.catalog, self.legacy)
            self.assertEqual(self.sidecar.read_bytes(), raw)

    def test_sidecar_real_change_and_new_ambiguous_sibling_after_preview_abort_import(self):
        self.sidecar.write_bytes(packet())
        plan = w.preview_import([self.photo], self.catalog, self.legacy)
        self.sidecar.write_bytes(packet('xmp:Rating="1"'))
        with self.assertRaises(x.XmpError):
            w.apply_import(plan, self.catalog, self.legacy)
        self.assertFalse(self.catalog.exists())
        self.sidecar.unlink()
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet())
        plan = w.preview_import([self.photo], self.catalog, self.legacy)
        self.photo.with_suffix(".cr3").write_bytes(b"raw")
        with self.assertRaises(x.XmpError):
            w.apply_import(plan, self.catalog, self.legacy)

    def test_ambiguous_stem_and_two_candidates_refused(self):
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet())
        self.assertEqual(x.sidecar_for(self.photo), stem)
        raw = self.photo.with_suffix(".cr3")
        raw.write_bytes(b"raw")
        with self.assertRaises(x.XmpError):
            x.sidecar_for(self.photo)
        raw.unlink()
        self.sidecar.write_bytes(packet())
        with self.assertRaises(x.XmpError):
            x.sidecar_for(self.photo)

    def test_second_export_failure_rolls_back_first_and_keeps_images(self):
        second = self.assets / "other.jpg"
        second.write_bytes(self.photo.read_bytes())
        self.seed(extra={w.identity(second): {"rating": 3}})
        self.sidecar.write_bytes(packet())
        before = self.sidecar.read_bytes()
        plan = w.preview_export([self.photo, second], self.catalog, self.legacy)
        with patch.object(w, "atomic_new", side_effect=PermissionError("second")), self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertEqual(self.sidecar.read_bytes(), before)
        self.assertFalse(second.with_name(second.name + ".xmp").exists())

    def test_export_stem_ownership_change_during_backup_prevents_write(self):
        self.seed({"rating": 5})
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet('xmp:Rating="1"'))
        before = stem.read_bytes()
        plan = w.preview_export([self.photo], self.catalog, self.legacy)
        original = w.backup_bytes

        def backup_and_introduce(*args):
            result = original(*args)
            self.photo.with_suffix(".cr3").write_bytes(b"new raw")
            return result

        with patch.object(w, "backup_bytes", side_effect=backup_and_introduce), patch.object(w, "atomic_bytes") as write, self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        write.assert_not_called()
        self.assertEqual(stem.read_bytes(), before)

    def test_export_existing_stem_late_raw_rolls_back_exact_old_packet(self):
        self.seed({"rating": 5})
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet('xmp:Rating="1"'))
        before, image = stem.read_bytes(), self.photo.read_bytes()
        plan = w.preview_export([self.photo], self.catalog, self.legacy)
        original = w.atomic_bytes
        intruder = self.photo.with_suffix(".raw")

        def write_and_introduce(path, raw):
            intruder.write_bytes(b"new raw")
            return original(path, raw)

        with patch.object(w, "atomic_bytes", side_effect=write_and_introduce), self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertEqual(stem.read_bytes(), before)
        self.assertEqual(self.photo.read_bytes(), image)
        self.assertEqual(intruder.read_bytes(), b"new raw")
        self.assertEqual([p.read_bytes() for p in (self.catalog.parent / "backups" / "xmp").iterdir()], [before])

    def test_export_new_qualified_late_stem_removes_own_output_only(self):
        self.seed({"rating": 5})
        plan = w.preview_export([self.photo], self.catalog, self.legacy)
        original = w.atomic_new
        intruder = self.photo.with_suffix(".xmp")
        external = packet('xmp:Rating="1"')

        def publish_and_introduce(path, raw):
            intruder.write_bytes(external)
            return original(path, raw)

        with patch.object(w, "atomic_new", side_effect=publish_and_introduce), self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertFalse(self.sidecar.exists())
        self.assertEqual(intruder.read_bytes(), external)

    def test_export_existing_qualified_late_stem_restores_own_output(self):
        self.seed({"rating": 5})
        self.sidecar.write_bytes(packet('xmp:Rating="1"'))
        before = self.sidecar.read_bytes()
        plan = w.preview_export([self.photo], self.catalog, self.legacy)
        original = w.atomic_bytes
        intruder = self.photo.with_suffix(".xmp")

        def write_and_introduce(path, raw):
            intruder.write_bytes(packet('xmp:Rating="2"'))
            return original(path, raw)

        with patch.object(w, "atomic_bytes", side_effect=write_and_introduce), self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertEqual(self.sidecar.read_bytes(), before)
        self.assertEqual(x.parse_packet(intruder.read_bytes()).rating, 2)

    def test_later_export_checks_previous_output_ownership_and_rolls_all_back(self):
        second = self.assets / "other.jpg"
        second.write_bytes(self.photo.read_bytes())
        self.seed(extra={w.identity(second): {"rating": 3}})
        plan = w.preview_export([self.photo, second], self.catalog, self.legacy)
        original = w.atomic_new

        def publish_and_introduce(path, raw):
            original(path, raw)
            if path.name == "other.jpg.xmp":
                self.photo.with_suffix(".xmp").write_bytes(packet('xmp:Rating="1"'))

        with patch.object(w, "atomic_new", side_effect=publish_and_introduce), self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertFalse(self.sidecar.exists())
        self.assertFalse(second.with_name(second.name + ".xmp").exists())
        self.assertEqual(x.parse_packet(self.photo.with_suffix(".xmp").read_bytes()).rating, 1)

    def test_embedded_jpeg_png_tiff_read_only_and_sidecar_precedence(self):
        for suffix in (".jpg", ".png", ".tiff"):
            with self.subTest(suffix=suffix):
                photo = self.assets / ("embedded" + suffix)
                image = Image.new("RGB", (5, 4), "green")
                if suffix == ".png":
                    info = PngImagePlugin.PngInfo()
                    info.add_itxt("XML:com.adobe.xmp", packet().decode())
                    image.save(photo, pnginfo=info)
                elif suffix == ".tiff":
                    image.save(photo, tiffinfo={700: packet()})
                else:
                    image.save(photo, xmp=packet())
                before = photo.read_bytes()
                plan = w.preview_import([photo], self.catalog, self.legacy)
                self.assertIn("內嵌", plan.summary[0])
                result = w.apply_import(plan, self.catalog, self.legacy)
                self.assertEqual(result.data[w.identity(photo)]["rating"], 4)
                self.assertEqual(photo.read_bytes(), before)
                photo.with_name(photo.name + ".xmp").write_bytes(packet('xmp:Rating="1"'))
                self.assertEqual(w.preview_import([photo], self.catalog, self.legacy).changes[w.identity(photo)], {"rating": 1})

    def test_embedded_change_after_preview_aborts_without_catalog_write(self):
        Image.new("RGB", (5, 3)).save(self.photo, xmp=packet())
        plan = w.preview_import([self.photo], self.catalog, self.legacy)
        Image.new("RGB", (5, 3)).save(self.photo, xmp=packet('xmp:Rating="1"'))
        with self.assertRaises(x.XmpError):
            w.apply_import(plan, self.catalog, self.legacy)
        self.assertFalse(self.catalog.exists())

    def test_replaced_photo_after_preview_blocks_sidecar_import_and_export(self):
        self.seed({"rating": 5})
        self.sidecar.write_bytes(packet('xmp:Rating="1"'))
        for preview, apply in ((w.preview_import, w.apply_import), (w.preview_export, w.apply_export)):
            with self.subTest(action=preview.__name__):
                plan = preview([self.photo], self.catalog, self.legacy)
                before_catalog, before_xmp = self.catalog.read_bytes(), self.sidecar.read_bytes()
                self.photo.unlink()
                self.photo.write_bytes(b"entirely new image " + preview.__name__.encode())
                replacement = self.photo.read_bytes()
                with self.assertRaises(x.XmpError):
                    apply(plan, self.catalog, self.legacy)
                self.assertEqual(self.catalog.read_bytes(), before_catalog)
                self.assertEqual(self.sidecar.read_bytes(), before_xmp)
                self.assertEqual(self.photo.read_bytes(), replacement)

    def test_replaced_embedded_photo_same_packet_does_not_receive_old_preview(self):
        raw = packet()
        Image.new("RGB", (5, 3), "red").save(self.photo, xmp=raw)
        plan = w.preview_import([self.photo], self.catalog, self.legacy)
        self.photo.unlink()
        Image.new("RGB", (5, 3), "blue").save(self.photo, xmp=raw)
        replacement = self.photo.read_bytes()
        self.assertEqual(x.embedded_packet(self.photo), raw)
        with self.assertRaises(x.XmpError):
            w.apply_import(plan, self.catalog, self.legacy)
        self.assertFalse(self.catalog.exists())
        self.assertEqual(self.photo.read_bytes(), replacement)

    def test_photo_replaced_during_export_rolls_back_owned_sidecar(self):
        self.seed({"rating": 5})
        self.sidecar.write_bytes(packet('xmp:Rating="1"'))
        before = self.sidecar.read_bytes()
        plan = w.preview_export([self.photo], self.catalog, self.legacy)
        original = w.atomic_bytes

        def replace_photo_and_write(path, raw):
            self.photo.write_bytes(b"new source bytes")
            return original(path, raw)

        with patch.object(w, "atomic_bytes", side_effect=replace_photo_and_write), self.assertRaises(x.XmpError):
            w.apply_export(plan, self.catalog, self.legacy)
        self.assertEqual(self.sidecar.read_bytes(), before)
        self.assertEqual(self.photo.read_bytes(), b"new source bytes")


class PairOperationTests(Fixture):
    def test_copy_move_rename_keep_unique_sidecar_and_catalog_unknown_fields(self):
        for operation in ("copy", "move", "rename"):
            with self.subTest(operation=operation):
                source = self.assets / f"{operation}.jpg"
                source.write_bytes(b"original image bytes")
                sidecar = source.with_name(source.name + ".xmp")
                sidecar.write_bytes(packet())
                snapshot = c.load_catalog(self.catalog, self.legacy)
                c.patch_catalog(self.catalog, self.legacy, snapshot.revision, {w.identity(source): {"rating": -1, "label": "x", "future": [1]}})
                target = source.with_name("renamed.jpg") if operation == "rename" else self.destination / source.name
                plan = w.preview_file_operation(operation, [source], self.catalog, self.legacy, destination=self.destination, rename=target.name if operation == "rename" else None)
                result = w.apply_file_operation(plan, self.catalog, self.legacy)
                self.assertEqual(target.read_bytes(), b"original image bytes")
                self.assertEqual(target.with_name(target.name + ".xmp").read_bytes(), packet())
                self.assertEqual(result.data[w.identity(target)], {"rating": -1, "label": "x", "future": [1]})
                self.assertEqual(source.exists(), operation == "copy")
                self.assertEqual(sidecar.exists(), operation == "copy")

    def test_target_both_sidecar_variants_preflight_even_without_source_sidecar(self):
        for qualified in (False, True):
            target = self.destination / self.photo.name
            collision = target.with_name(target.name + ".xmp") if qualified else target.with_suffix(".xmp")
            collision.write_bytes(packet())
            with self.assertRaises(x.XmpError):
                w.preview_file_operation("copy", [self.photo], self.catalog, self.legacy, destination=self.destination)
            self.assertFalse(target.exists())
            collision.unlink()
        self.sidecar.write_bytes(packet())
        (self.destination / "photo.xmp").write_bytes(packet())
        with self.assertRaises(x.XmpError):
            w.preview_file_operation("move", [self.photo], self.catalog, self.legacy, destination=self.destination)

    def test_batch_stem_ownership_and_target_association_race_are_refused(self):
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet())
        otherdir = self.root / "other"
        otherdir.mkdir()
        raw = otherdir / "photo.cr3"
        raw.write_bytes(b"raw")
        with self.assertRaises(x.XmpError):
            w.preview_file_operation("copy", [self.photo, raw], self.catalog, self.legacy, destination=self.destination)
        plan = w.preview_file_operation("move", [self.photo], self.catalog, self.legacy, destination=self.destination)
        (self.destination / "photo.jpg.xmp").write_bytes(packet())
        with self.assertRaises(x.XmpError):
            w.apply_file_operation(plan, self.catalog, self.legacy)
        self.assertTrue(self.photo.exists())
        self.assertTrue(stem.exists())

    def test_pair_second_failure_and_catalog_commit_failure_roll_back(self):
        self.seed()
        self.sidecar.write_bytes(packet())
        before = self.catalog.read_bytes()
        original = w.move_exclusive
        calls = 0

        def fail_second(source, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError("sidecar locked")
            return original(source, target)

        plan = w.preview_file_operation("move", [self.photo], self.catalog, self.legacy, destination=self.destination)
        with patch.object(w, "move_exclusive", side_effect=fail_second), self.assertRaises(x.XmpError):
            w.apply_file_operation(plan, self.catalog, self.legacy)
        self.assertTrue(self.photo.exists())
        self.assertTrue(self.sidecar.exists())
        self.assertEqual(list(self.destination.iterdir()), [])
        with patch.object(c.CatalogTransaction, "commit", side_effect=PermissionError("catalog locked")), self.assertRaises(x.XmpError):
            w.apply_file_operation(plan, self.catalog, self.legacy)
        self.assertTrue(self.photo.exists())
        self.assertTrue(self.sidecar.exists())
        self.assertEqual(self.catalog.read_bytes(), before)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_destination_same_stem_image_after_preview_prevents_any_move(self):
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet())
        plan = w.preview_file_operation("move", [self.photo], self.catalog, self.legacy, destination=self.destination)
        intruder = self.destination / "photo.cr3"
        intruder.write_bytes(b"external raw")
        with self.assertRaises(x.XmpError):
            w.apply_file_operation(plan, self.catalog, self.legacy)
        self.assertTrue(self.photo.exists())
        self.assertEqual(stem.read_bytes(), packet())
        self.assertEqual(list(self.destination.iterdir()), [intruder])

    def test_destination_same_stem_image_during_move_rolls_pair_back(self):
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(packet())
        plan = w.preview_file_operation("move", [self.photo], self.catalog, self.legacy, destination=self.destination)
        original = w.move_exclusive
        intruder = self.destination / "photo.cr3"

        def move_and_introduce(source, target):
            original(source, target)
            if target.suffix.lower() == ".xmp":
                intruder.write_bytes(b"external raw")

        with patch.object(w, "move_exclusive", side_effect=move_and_introduce), self.assertRaises(x.XmpError):
            w.apply_file_operation(plan, self.catalog, self.legacy)
        self.assertTrue(self.photo.exists())
        self.assertTrue(stem.exists())
        self.assertEqual(list(self.destination.iterdir()), [intruder])

    def test_partial_rollback_is_reported_with_exact_path(self):
        self.sidecar.write_bytes(packet())
        original = w.move_exclusive
        calls = 0

        def fail_after_photo(source, target):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise PermissionError("locked")
            return original(source, target)

        plan = w.preview_file_operation("move", [self.photo], self.catalog, self.legacy, destination=self.destination)
        with patch.object(w, "move_exclusive", side_effect=fail_after_photo), self.assertRaisesRegex(x.XmpError, "部分回復失敗") as error:
            w.apply_file_operation(plan, self.catalog, self.legacy)
        self.assertIn(str(self.photo), str(error.exception))
        self.assertTrue((self.destination / self.photo.name).exists())
        self.assertTrue(self.sidecar.exists())

    def test_trash_group_includes_unique_sidecar_and_refuses_ambiguity(self):
        self.sidecar.write_bytes(packet())
        self.assertEqual(w.trash_group([self.photo]), [self.photo, self.sidecar])
        self.photo.with_suffix(".xmp").write_bytes(packet())
        with self.assertRaises(x.XmpError):
            w.trash_group([self.photo])


if __name__ == "__main__":
    unittest.main()
