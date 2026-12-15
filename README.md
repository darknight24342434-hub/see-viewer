# SEE Viewer

SEE Viewer is a desktop file browser for image and media collections, built with Python and Qt for Python (PySide6). Browse folders, scan a folder tree, inspect a thumbnail wall, and open supported files in focused preview windows.

## Features

- Folder tree and thumbnail wall with filtering, sorting, and file operations.
- Previews for common images, camera RAW formats, PSD/PSB, PDF, HDR/EXR, SVG, and video. Office and other documents can be opened through configured external applications.
- Optional Windows Explorer thumbnail provider source in `shell_thumbs/src/`.
- Safe external application launch using argument lists rather than shell command strings.
- Keyboard navigation and viewing shortcuts listed below.

Format support depends on installed optional decoders and the file variant. RAW and proprietary formats may not all decode identically.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| Mouse wheel | Previous or next item |
| Ctrl + mouse wheel, `+` / `-` | Zoom |
| `1` | Actual size |
| `F` | Fit to window |
| `F11` | Toggle full screen |
| `Esc` | Return to the thumbnail wall |
| `F2` | Rename selected item |
| `Delete` | Delete selected item |
| `Ctrl+P` | Print |
| `Ctrl+I` | Toggle details panel |

## Installation

Python 3.10 or newer is required. On Windows, run these commands from the repository root:

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
python run_bridge.py
```

On other platforms, create and activate a virtual environment with your platform's Python launcher, install the project with `python -m pip install -e .`, and start it with `python run_bridge.py`. Some platform-specific functions, including the optional Explorer provider, are Windows-only.

### External applications

Copy `external_apps.example.json` to `external_apps.json` and set paths for the applications you use. You may instead set `SEE_POTPLAYER` and `SEE_READALL_ROOT` environment variables. Without a local configuration, built-in previews continue to work and external-app launch actions report that a local app must be configured. The local configuration file is ignored by Git.

## Development and tests

Install test dependencies and run the suite with Qt's offscreen platform so tests do not show windows:

```powershell
python -m pip install -e .
$env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).
