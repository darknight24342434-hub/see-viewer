"""Atomic, merged application settings. Invalid existing files are never replaced."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class SettingsError(ValueError):
    pass


def read_settings(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SettingsError(f"無法讀取設定：{exc}") from exc
    if not isinstance(data, dict):
        raise SettingsError("設定必須是 JSON 物件")
    return data


def merge_settings(path: Path, changes: dict[str, Any]) -> None:
    current = read_settings(path)
    updated = {**current, **changes}
    if current == updated:
        return
    temporary = None
    try:
        content = json.dumps(updated, ensure_ascii=False, indent=2, allow_nan=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix="settings-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        raise SettingsError(f"無法儲存設定：{exc}") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Never hide the original save error with cleanup failure.
