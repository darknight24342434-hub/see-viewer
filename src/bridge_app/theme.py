"""SEE UI Theme: Dark clean photo-first design for PySide6 6.11.1"""
import os
from pathlib import Path

from PySide6.QtGui import QFont, QPalette, QColor
from PySide6.QtWidgets import QApplication, QMainWindow, QLabel, QSplitter, QToolBar, QWidget
from PySide6.QtGui import QFontDatabase
from PySide6.QtCore import Qt

QSS = """
QWidget { background-color: #121315; color: #D4D7DC; font-family: 'Microsoft JhengHei UI'; font-size: 10pt; outline: none; }
QMainWindow, QSplitter { background-color: #121315; }
QLabel { background-color: transparent; }
QSplitter::handle { background-color: #1C1E22; width: 2px; height: 2px; }

QToolBar { background-color: #181A1D; border: none; spacing: 6px; padding: 3px 8px; }
QToolBar#primary_toolbar { border-bottom: 1px solid #23272D; }
QToolBar#filter_toolbar { border-bottom: 1px solid #23272D; }
QToolBar QToolButton { background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 5px 9px; color: #C5C9D0; }
QToolBar QToolButton:hover { background-color: #242830; color: #FFFFFF; }
QToolBar QToolButton:pressed, QToolBar QToolButton:checked { background-color: #1E293B; border-color: #38BDF8; color: #38BDF8; }
QToolBar::separator { width: 1px; background-color: #262B33; margin: 6px 5px; }

QLabel#SeeBrand { color: #38BDF8; font-weight: bold; font-size: 11pt; padding: 0 10px 0 2px; }
QLabel#toolbarLabel { color: #8993A2; padding-left: 2px; }

QTreeView#folder_tree { background-color: #15171A; border: none; border-right: 1px solid #1E2126; padding: 4px; show-decoration-selected: 1; }
QTreeView#folder_tree::item { height: 26px; border-radius: 4px; padding-left: 2px; }
QTreeView#folder_tree::item:hover { background-color: #1E2228; color: #FFFFFF; }
QTreeView#folder_tree::item:selected { background-color: #1E2A38; color: #38BDF8; }

QListWidget#asset_list { background-color: #121315; border: none; padding: 8px; }
QListWidget#asset_list::item { background-color: #181A1D; border: 1px solid #20242B; border-radius: 6px; padding: 4px; margin: 4px; color: #A0A5AD; }
QListWidget#asset_list::item:hover { background-color: #20242D; border-color: #2E3642; color: #F1F5F9; }
QListWidget#asset_list::item:selected { background-color: #132738; border: 1px solid #0284C7; color: #E0F2FE; }

QScrollArea#preview_scroll { background-color: #0A0A0B; border: none; }
QLabel#preview_label { background-color: #08090B; color: #64748B; border: none; }

QTableWidget#meta_table { background-color: #16181B; border: none; border-top: 1px solid #202328; gridline-color: transparent; }
QTableWidget#meta_table::item { padding: 4px 8px; border-bottom: 1px solid #1B1E23; }
QTableWidget#meta_table::item:selected { background-color: #1E293B; color: #38BDF8; }
QHeaderView::section { background-color: #181A1E; color: #788190; border: none; border-bottom: 1px solid #242830; padding: 4px 8px; font-weight: 600; }

QLineEdit#search_box { background-color: #1A1D21; border: 1px solid #292E36; border-radius: 5px; padding: 4px 8px; color: #E2E8F0; selection-background-color: #0369A1; }
QLineEdit#search_box:focus { border-color: #38BDF8; background-color: #1D2127; }
QWidget#details_panel { background-color: #15171A; border-left: 1px solid #23272D; }
QPushButton { background-color: #1A1D21; border: 1px solid #2B3038; border-radius: 5px; padding: 5px 9px; }
QPushButton:hover { background-color: #252A32; border-color: #3B4654; }
QPushButton:pressed, QPushButton:checked { background-color: #1E293B; border-color: #38BDF8; color: #7DD3FC; }

QMenu#see_context_menu, QMenu#see_context_menu QMenu { background-color: #181A1D; color: #D4D7DC; border: 1px solid #2A2D32; padding: 4px; }
QMenu#see_context_menu::item, QMenu#see_context_menu QMenu::item { padding: 6px 26px 6px 12px; border-radius: 4px; }
QMenu#see_context_menu::item:selected, QMenu#see_context_menu QMenu::item:selected { background-color: #262B33; color: #7DD3FC; }
QMenu#see_context_menu::item:disabled, QMenu#see_context_menu QMenu::item:disabled { color: #626A76; background: transparent; }
QMenu#see_context_menu::separator, QMenu#see_context_menu QMenu::separator { height: 1px; background-color: #2A2D32; margin: 4px 6px; }
QMenu#see_context_menu::icon, QMenu#see_context_menu QMenu::icon { padding-left: 5px; }

QComboBox { background-color: #1A1D21; border: 1px solid #292E36; border-radius: 4px; padding: 3px 24px 3px 8px; color: #CBD5E1; min-height: 22px; }
QComboBox:hover { border-color: #3D4450; }
QComboBox:focus { border-color: #38BDF8; }
QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: top right; width: 20px; border: none; }
QComboBox QAbstractItemView { background-color: #181B1F; border: 1px solid #2B303A; selection-background-color: #1E293B; selection-color: #38BDF8; padding: 2px; }

QSlider::groove:horizontal { height: 4px; background: #23272F; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #0284C7; border-radius: 2px; }
QSlider::handle:horizontal { background: #CBD5E1; width: 12px; margin-top: -4px; margin-bottom: -4px; border-radius: 6px; }
QSlider::handle:horizontal:hover { background: #38BDF8; }

QScrollBar:vertical { background: #121315; width: 8px; margin: 0; }
QScrollBar::handle:vertical { background: #262B33; min-height: 24px; border-radius: 4px; margin: 1px; }
QScrollBar::handle:vertical:hover { background: #3A424E; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical, QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; height: 0; }
QScrollBar:horizontal { background: #121315; height: 8px; margin: 0; }
QScrollBar::handle:horizontal { background: #262B33; min-width: 24px; border-radius: 4px; margin: 1px; }
QScrollBar::handle:horizontal:hover { background: #3A424E; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal, QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: none; width: 0; }

QWidget#lightbox { background-color: #0A0B0D; }
QWidget#viewer_toolbar { background-color: rgba(22, 24, 28, 0.88); border: 1px solid #2B313C; border-radius: 6px; }
"""

def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    # Qt's offscreen platform may not expose installed Windows fonts to its
    # font database. Register the OS-provided Traditional Chinese face when
    # needed; this does not copy or modify the system font.
    font_family = "Microsoft JhengHei UI"
    if not QFontDatabase.hasFamily(font_family):
        windows_dir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
        if windows_dir:
            for filename in ("msjh.ttc", "msyh.ttc"):
                font_path = Path(windows_dir) / "Fonts" / filename
                if font_path.is_file():
                    QFontDatabase.addApplicationFont(str(font_path))
                    if QFontDatabase.hasFamily(font_family):
                        break
    font = QFont(font_family, 10)
    font.setStyleHint(QFont.StyleHint.SansSerif)
    app.setFont(font)

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#121315"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#D4D7DC"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#15171A"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#181A1D"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#1A1D21"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#F1F5F9"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#D4D7DC"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#1A1D21"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#D4D7DC"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#0284C7"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#525866"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#525866"))
    app.setPalette(palette)
    app.setStyleSheet(QSS)

def polish_window(window: QMainWindow) -> None:
    attrs = ["folder_tree", "asset_list", "preview_scroll", "preview_label", "meta_table", "search_box",
             "thumb_slider", "breadcrumb", "lightbox", "viewer_toolbar", "info_label", "details_panel"]
    for name in attrs:
        w = getattr(window, name, None)
        if w is not None:
            w.setObjectName(name)

    if hasattr(window, "preview_label") and window.preview_label:
        window.preview_label.setStyleSheet("")
        window.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

    if hasattr(window, "folder_tree") and window.folder_tree:
        window.folder_tree.setIndentation(22)

    if hasattr(window, "asset_list") and window.asset_list:
        window.asset_list.setSpacing(12)

    if hasattr(window, "meta_table") and window.meta_table:
        window.meta_table.setShowGrid(False)
        window.meta_table.setAlternatingRowColors(False)
        v_header = window.meta_table.verticalHeader()
        if v_header:
            v_header.setDefaultSectionSize(28)
            v_header.hide()

    if hasattr(window, "search_box") and window.search_box:
        sb = window.search_box
        sb.setPlaceholderText("搜尋檔名")
        sb.setClearButtonEnabled(True)
        sb.setMinimumWidth(180)
        sb.setMaximumWidth(320)
        sb.setToolTip("只依檔名篩選")

    for index, bar in enumerate(window.findChildren(QToolBar)):
        bar.setMinimumHeight(38)
        bar.setContentsMargins(4, 1, 4, 1)
        if index == 0 and not bar.findChild(QLabel, "SeeBrand"):
            brand = QLabel("SEE", bar)
            brand.setObjectName("SeeBrand")
            actions = bar.actions()
            if actions:
                bar.insertWidget(actions[0], brand)
            else:
                bar.addWidget(brand)

    splitter = window.findChild(QSplitter)
    if splitter and splitter.count() >= 3:
        splitter.setHandleWidth(3)

    # Object-name selectors are assigned above, after QApplication's global
    # stylesheet was installed. Force Qt to resolve the specific rules now;
    # otherwise labels can keep the generic QWidget background and item cards
    # can remain on their pre-theme style until another style change occurs.
    for widget in (window, *window.findChildren(QWidget)):
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
        widget.update()
