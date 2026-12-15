# SEE Viewer

SEE Viewer 是以 Python 與 PySide6 製作的桌面檔案瀏覽器，適合瀏覽圖片與媒體資料夾。它提供資料夾樹狀檢視、縮圖牆，以及獨立的檔案預覽視窗。

## 功能

- 瀏覽資料夾樹狀結構與縮圖牆，並可篩選、排序及操作檔案。
- 預覽常見圖片、相機 RAW、PSD/PSB、PDF、HDR/EXR、SVG 與影片。Office 文件及其他文件可透過設定的外部應用程式開啟。
- `shell_thumbs/src/` 提供選用的 Windows 檔案總管縮圖提供者原始碼。
- 啟動外部應用程式時使用分開的參數傳遞，不透過 shell 組合命令字串。
- 支援下方列出的鍵盤操作。

格式支援取決於已安裝的解碼器及檔案變體；不同相機的專有 RAW 格式解碼結果可能有所差異。

## 快速鍵

| 按鍵 | 功能 |
| --- | --- |
| 滑鼠滾輪 | 上一個／下一個項目 |
| Ctrl + 滾輪、`+`／`-` | 縮放 |
| `1` | 原始尺寸 |
| `F` | 符合視窗 |
| `F11` | 切換全螢幕 |
| `Esc` | 返回縮圖牆 |
| `F2` | 重新命名選取項目 |
| `Delete` | 刪除選取項目 |
| `Ctrl+P` | 列印 |
| `Ctrl+I` | 切換詳細資訊面板 |

## 安裝

需要 Python 3.10 或更新版本。在 Windows 的專案根目錄執行：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
python run_bridge.py
```

其他平台請使用該平台的 Python 指令建立並啟用虛擬環境，再執行 `python -m pip install -e .` 與 `python run_bridge.py`。選用的檔案總管縮圖提供者等部分功能僅支援 Windows。

### 外部應用程式

將 `external_apps.example.json` 複製為 `external_apps.json`，並填入要使用的應用程式路徑。也可設定 `SEE_POTPLAYER` 與 `SEE_READALL_ROOT` 環境變數。沒有本機設定時，內建預覽仍可使用；外部應用程式功能會提示需要設定。本機設定檔已加入 Git 忽略清單。

## 開發與測試

安裝測試相依套件，並使用 Qt offscreen 平台執行測試，避免顯示視窗：

```powershell
python -m pip install -e .
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s tests -v
```

## 授權

MIT 授權，詳見 [LICENSE](LICENSE)。
