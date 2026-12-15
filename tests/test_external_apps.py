"""Argument-safe handoff tests; never start the external applications."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.bridge_app import external_apps


class ExternalAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_root = Path(str(Path(tempfile.gettempdir()) / "see-viewer-tests"))
        self.temp_root.mkdir(parents=True, exist_ok=True)
        self.temp = Path(tempfile.mkdtemp(prefix="external-apps-", dir=self.temp_root))
        self.appdir = self.temp / "外部程式 空格 & (測試)"
        self.appdir.mkdir()
        self.potplayer = self.appdir / "Pot Player.exe"
        self.potplayer.write_bytes(b"test executable placeholder")
        self.readall = self.temp / "READALL 根目錄"
        (self.readall / "node_modules" / "electron" / "dist").mkdir(parents=True)
        (self.readall / "node_modules" / "electron" / "dist" / "electron.exe").write_bytes(b"placeholder")
        (self.readall / "src").mkdir()
        (self.readall / "src" / "reader-main.cjs").write_text("// placeholder", encoding="utf-8")
        self.config = self.temp / "external_apps.json"
        self.config.write_text(json.dumps({"potplayer": str(self.potplayer), "readall_root": str(self.readall)}, ensure_ascii=False), encoding="utf-8")
        self.patchers = [
            patch.object(external_apps, "CONFIG_PATH", self.config),
            patch.dict(os.environ, {"SEE_POTPLAYER": "", "SEE_READALL_ROOT": ""}),
        ]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)

    def test_potplayer_argv_and_launch_are_separate_arguments_without_shell(self):
        movie = self.temp / '影片 空格 & (引號 ” ; $).mp4'
        movie.write_bytes(b"video placeholder")
        expected = [str(self.potplayer.resolve()), str(movie.resolve())]
        self.assertEqual(external_apps.command_for("potplayer", movie), expected)
        with patch.object(external_apps.subprocess, "Popen") as popen:
            external_apps.launch_potplayer(movie)
        args, kwargs = popen.call_args
        self.assertEqual(args[0], expected)
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["cwd"], str(self.potplayer.parent))
        self.assertNotIn("ELECTRON_RUN_AS_NODE", kwargs["env"])

    def test_readall_argv_passes_root_and_document_as_distinct_unicode_args(self):
        document = self.temp / '報告 空格 & (測試 ” ;).pdf'
        document.write_bytes(b"pdf placeholder")
        expected = [str((self.readall / "node_modules" / "electron" / "dist" / "electron.exe").resolve()),
                    str(self.readall.resolve()), str(document.resolve())]
        self.assertEqual(external_apps.command_for("readall", document), expected)
        with patch.object(external_apps.subprocess, "Popen") as popen:
            external_apps.launch_readall(document)
        args, kwargs = popen.call_args
        self.assertEqual(args[0], expected)
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["cwd"], str(Path(expected[0]).parent))

    def test_invalid_file_kind_missing_executable_and_unknown_app_fail_closed(self):
        txt = self.temp / "unsupported.txt"
        txt.write_text("data", encoding="utf-8")
        with self.assertRaises(external_apps.ExternalAppError):
            external_apps.command_for("potplayer", txt)
        with self.assertRaises(external_apps.ExternalAppError):
            external_apps.command_for("readall", self.potplayer)
        with self.assertRaises(external_apps.ExternalAppError):
            external_apps.command_for("potplayer", self.temp / "missing.mp4")
        with self.assertRaises(external_apps.ExternalAppError):
            external_apps.command_for("unregistered", txt)
        with patch.object(external_apps, "CONFIG_PATH", self.temp / "missing-config.json"):
            with self.assertRaises(external_apps.ExternalAppError):
                external_apps.command_for("potplayer", self.temp / "not-there.mp4")
            movie = self.temp / "unconfigured.mp4"
            movie.write_bytes(b"video placeholder")
            with self.assertRaisesRegex(external_apps.ExternalAppError, "external_apps.example.json"):
                external_apps.command_for("potplayer", movie)


if __name__ == "__main__":
    unittest.main()
