"""Explicit local application handoff; arguments never pass through a shell."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess


class ExternalAppError(ValueError):
    pass


CONFIG_PATH = Path(__file__).resolve().parents[2] / "external_apps.json"


def _config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        value = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("設定必須是物件")
        return value
    except (OSError, ValueError) as exc:
        raise ExternalAppError(f"無法讀取外部程式設定 {CONFIG_PATH}：{exc}") from exc


def _file(path: Path) -> Path:
    path = Path(path).resolve()
    if not path.is_file():
        raise ExternalAppError("檔案已移動或不存在。")
    return path


def command_for(app: str, path: Path) -> list[str]:
    path = _file(path)
    config = _config()
    if app == "potplayer":
        from .formats import VIDEO_EXTS
        if path.suffix.lower() not in VIDEO_EXTS:
            raise ExternalAppError("請選擇影片檔案。")
        exe = Path(os.environ.get("SEE_POTPLAYER", "") or config.get("potplayer", ""))
        if not exe.is_absolute() or not exe.is_file() or exe.suffix.lower() != ".exe":
            raise ExternalAppError("PotPlayer is not configured. Copy external_apps.example.json to external_apps.json and set its path.")
        return [str(exe), str(path)]
    if app == "readall":
        allowed = {".pdf", ".docx", ".xlsx", ".xls", ".ods", ".csv", ".tsv", ".pptx", ".txt", ".md", ".json", ".xml", ".log", ".html", ".htm"}
        if path.suffix.lower() not in allowed:
            raise ExternalAppError("READALL 不支援這種檔案類型。")
        root = Path(os.environ.get("SEE_READALL_ROOT", "") or config.get("readall_root", ""))
        exe = root / "node_modules" / "electron" / "dist" / "electron.exe"
        if not root.is_absolute() or not exe.is_file() or not (root / "src" / "reader-main.cjs").is_file():
            raise ExternalAppError("READALL is not configured. Copy external_apps.example.json to external_apps.json and set its path.")
        # Bypass its .cmd launcher, which does not forward document arguments.
        return [str(exe), str(root), str(path)]
    raise ExternalAppError("未知的外部應用程式。")


def _launch(app: str, path: Path) -> None:
    args = command_for(app, path)
    env = os.environ.copy()
    env.pop("ELECTRON_RUN_AS_NODE", None)
    try:
        subprocess.Popen(args, shell=False, cwd=str(Path(args[0]).parent), env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as exc:
        raise ExternalAppError(f"無法啟動程式：{exc}") from exc


def launch_potplayer(path: Path) -> None:
    _launch("potplayer", path)


def launch_readall(path: Path) -> None:
    _launch("readall", path)
