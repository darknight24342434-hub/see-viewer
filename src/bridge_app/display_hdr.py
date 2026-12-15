"""Read-only Windows display HDR state. Never change system display settings."""
from __future__ import annotations

import ctypes as C
import sys

U32 = C.c_uint32
I32 = C.c_int32


class Luid(C.Structure):
    _fields_ = [("low", U32), ("high", I32)]


class Rational(C.Structure):
    _fields_ = [("numerator", U32), ("denominator", U32)]


class Source(C.Structure):
    _fields_ = [("adapter", Luid), ("id", U32), ("mode", U32), ("status", U32)]


class Target(C.Structure):
    _fields_ = [("adapter", Luid), ("id", U32), ("mode", U32), ("technology", U32),
                ("rotation", U32), ("scaling", U32), ("refresh", Rational),
                ("scan", U32), ("available", I32), ("status", U32)]


class DisplayPath(C.Structure):
    _fields_ = [("source", Source), ("target", Target), ("flags", U32)]


class Mode(C.Structure):
    _fields_ = [("kind", U32), ("id", U32), ("adapter", Luid), ("data", C.c_byte * 48)]


class Header(C.Structure):
    _fields_ = [("type", U32), ("size", U32), ("adapter", Luid), ("id", U32)]


class ColorInfo2(C.Structure):
    _fields_ = [("header", Header), ("flags", U32), ("encoding", U32), ("bits", U32), ("mode", U32)]


class ColorInfo(C.Structure):
    _fields_ = [("header", Header), ("flags", U32), ("encoding", U32), ("bits", U32)]


class WhiteLevel(C.Structure):
    _fields_ = [("header", Header), ("level", U32)]


class SourceName(C.Structure):
    _fields_ = [("header", Header), ("name", C.c_wchar * 32)]


class TargetName(C.Structure):
    _fields_ = [("header", Header), ("flags", U32), ("technology", U32),
                ("manufacturer", C.c_uint16), ("product", C.c_uint16), ("connector", U32),
                ("name", C.c_wchar * 64), ("path", C.c_wchar * 128)]


def query_displays() -> list[dict]:
    if sys.platform != "win32":
        return []
    api = C.WinDLL("user32", use_last_error=True)
    api.GetDisplayConfigBufferSizes.argtypes = [U32, C.POINTER(U32), C.POINTER(U32)]
    api.QueryDisplayConfig.argtypes = [U32, C.POINTER(U32), C.POINTER(DisplayPath), C.POINTER(U32), C.POINTER(Mode), C.c_void_p]
    api.DisplayConfigGetDeviceInfo.argtypes = [C.POINTER(Header)]
    for _ in range(3):
        count, modes = U32(), U32()
        if api.GetDisplayConfigBufferSizes(2, C.byref(count), C.byref(modes)) != 0:
            return []
        if count.value > 128 or modes.value > 1024:
            return []
        paths, mode_array = (DisplayPath * count.value)(), (Mode * modes.value)()
        error = api.QueryDisplayConfig(2, C.byref(count), paths, C.byref(modes), mode_array, None)
        if error == 122:  # A display was hotplugged between the two queries.
            continue
        if error:
            return []
        result = []
        for path in paths[:count.value]:
            target = path.target
            def request(obj, kind, adapter=target.adapter, identifier=target.id):
                obj.header = Header(kind, C.sizeof(obj), adapter, identifier)
                return api.DisplayConfigGetDeviceInfo(C.byref(obj.header)) == 0
            source_name, target_name = SourceName(), TargetName()
            request(source_name, 1, path.source.adapter, path.source.id)
            request(target_name, 2)
            row = {"gdi_name": source_name.name, "name": target_name.name,
                   "hdr_supported": None, "hdr_active": None, "bits_per_channel": None}
            white = WhiteLevel()
            if request(white, 11) and 0 < white.level <= 20000:
                row["sdr_white_nits"] = white.level * 80.0 / 1000.0
            current = ColorInfo2()
            if request(current, 15):
                row.update(hdr_supported=bool(current.flags & 16), hdr_active=current.mode == 2,
                           bits_per_channel=current.bits, active_mode={0:"SDR",1:"WCG",2:"HDR"}.get(current.mode,"unknown"), api="advanced_color_info_2")
            else:
                legacy = ColorInfo()
                if request(legacy, 9):
                    # Legacy Windows distinguishes WCG via wideColorEnforced.
                    row.update(hdr_supported=bool(legacy.flags & 1) and not bool(legacy.flags & 4),
                               hdr_active=bool(legacy.flags & 2) and not bool(legacy.flags & 4),
                               bits_per_channel=legacy.bits, api="advanced_color_info_legacy")
            result.append(row)
        return result
    return []


def display_for_screen(screen_name: str) -> dict | None:
    """Use the actual target screen, never another monitor's HDR capability."""
    matches = [item for item in query_displays() if item["gdi_name"].casefold() == screen_name.casefold()]
    # A cloned source can drive multiple physical targets. Do not infer which
    # target presents the window, or approve HDR from only one of those targets.
    return matches[0] if len(matches) == 1 else None


def display_for_window(native_id: int) -> dict | None:
    """Map HWND to its physical monitor, independent of Qt's friendly name/DPI."""
    if sys.platform != "win32" or not native_id:
        return None
    class Rect(C.Structure):
        _fields_ = [(name, I32) for name in ("left", "top", "right", "bottom")]
    class MonitorInfo(C.Structure):
        _fields_ = [("size", U32), ("monitor", Rect), ("work", Rect),
                    ("flags", U32), ("device", C.c_wchar * 32)]
    api = C.WinDLL("user32", use_last_error=True)
    api.MonitorFromWindow.argtypes = [C.c_void_p, U32]
    api.MonitorFromWindow.restype = C.c_void_p
    api.GetMonitorInfoW.argtypes = [C.c_void_p, C.POINTER(MonitorInfo)]
    monitor = api.MonitorFromWindow(native_id, 0)
    info = MonitorInfo()
    info.size = C.sizeof(info)
    if monitor and api.GetMonitorInfoW(monitor, C.byref(info)):
        return display_for_screen(info.device)
    return None
