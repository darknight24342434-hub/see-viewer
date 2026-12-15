import sys
import os

# pythonw.exe（桌面捷徑雙擊）沒有 console，sys.stdout/stderr 會是 None，
# 任何 print/logging 寫入都會在 GUI 啟動時丟例外導致「打不開」。
# 這裡先把 None 導到 log 檔，確保雙擊捷徑也能正常開，並保留執行紀錄。
if sys.stdout is None or sys.stderr is None:
    _logpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "see_runtime.log")
    _log = open(_logpath, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

from src.bridge_app.main import main


if __name__ == "__main__":
    raise SystemExit(main())
