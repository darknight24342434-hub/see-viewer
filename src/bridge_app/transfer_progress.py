"""Background copy/move worker and its non-cancellable progress/result dialog."""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from pathlib import Path
from threading import Event
import time
from typing import Any

from PySide6.QtCore import QThread, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import xmp_workflow
from .catalog import CatalogSnapshot
from .file_operation_dialogs import FileConflictDialog, FileOperationSummaryDialog


_STYLE = """
QDialog { background: #121315; color: #D4D7DC; }
QLabel { color: #D4D7DC; }
QLabel#transferStage { color: #38BDF8; font-weight: 600; }
QLabel#transferCount { color: #AAB1BC; }
QLabel#transferCurrent { color: #F3F4F6; font-weight: 600; }
QLabel#transferPath { color: #A3AAB5; }
QLabel#transferError { color: #FDA4AF; }
QPlainTextEdit { background: #181A1D; color: #D4D7DC; border: 1px solid #343941; border-radius: 5px; padding: 8px; selection-background-color: #075985; }
QProgressBar { background: #181A1D; color: #D4D7DC; border: 1px solid #343941; border-radius: 5px; min-height: 22px; text-align: center; }
QProgressBar::chunk { background: #0284C7; border-radius: 4px; }
QPushButton { background: #1B1E22; color: #D4D7DC; border: 1px solid #343941; border-radius: 5px; padding: 7px 16px; min-width: 84px; }
QPushButton:hover { background: #252A32; border-color: #4B5563; }
QPushButton:focus { border-color: #38BDF8; }
"""


class ByteRateEstimator:
    """Rolling byte-rate estimate with an explicit idle timeout."""

    def __init__(self, window_seconds: float = 2.0, stale_seconds: float = 1.5) -> None:
        self.window_seconds = max(0.2, float(window_seconds))
        self.stale_seconds = max(0.2, float(stale_seconds))
        self._samples: deque[tuple[float, int]] = deque()
        self._last_change: float | None = None
        self._last_written = 0

    def reset(self, written: int = 0, now: float | None = None) -> None:
        timestamp = time.monotonic() if now is None else float(now)
        self._samples.clear()
        self._samples.append((timestamp, max(0, int(written))))
        self._last_change = timestamp
        self._last_written = max(0, int(written))

    def update(self, written: int, now: float | None = None) -> tuple[float | None, float | None]:
        timestamp = time.monotonic() if now is None else float(now)
        count = max(0, int(written))
        if not self._samples or count < self._last_written:
            self.reset(count, timestamp)
            return None, None
        if count > self._last_written:
            self._samples.append((timestamp, count))
            self._last_change = timestamp
            self._last_written = count
        return self.snapshot(timestamp)

    def snapshot(self, now: float | None = None) -> tuple[float | None, float | None]:
        timestamp = time.monotonic() if now is None else float(now)
        if self._last_change is None or timestamp - self._last_change > self.stale_seconds:
            return None, None
        cutoff = timestamp - self.window_seconds
        while len(self._samples) > 2 and self._samples[1][0] < cutoff:
            self._samples.popleft()
        if len(self._samples) < 2:
            return None, None
        start_time, start_bytes = self._samples[0]
        end_time, end_bytes = self._samples[-1]
        elapsed = max(timestamp, end_time) - start_time
        if elapsed <= 0 or end_bytes <= start_bytes:
            return None, None
        rate = (end_bytes - start_bytes) / elapsed
        return rate, None

    def estimate(self, written: int, total_bytes: int, now: float | None = None) -> tuple[float | None, float | None]:
        timestamp = time.monotonic() if now is None else float(now)
        self.update(written, timestamp)
        rate, _ = self.snapshot(timestamp)
        remaining = max(0, int(total_bytes) - max(0, int(written)))
        eta = remaining / rate if rate and rate > 0 else None
        return rate, eta


def _format_bytes(value: int | float) -> str:
    amount = max(0.0, float(value))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024.0 or unit == "TiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024.0
    return f"{amount:.1f} TiB"


def _format_eta(seconds: float) -> str:
    remaining = max(0, int(seconds + 0.5))
    hours, remainder = divmod(remaining, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


class TransferWorker(QThread):
    """Run preview and guarded file/catalog transaction outside the GUI thread."""

    progress = Signal(object)

    def __init__(
        self,
        operation: str,
        paths: Sequence[Path],
        destination: Path,
        catalog: Path,
        legacy: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if operation not in {"copy", "move"}:
            raise ValueError("operation must be 'copy' or 'move'")
        self.operation = operation
        self.paths = tuple(Path(path) for path in paths)
        self.destination = Path(destination)
        self.catalog = Path(catalog)
        self.legacy = Path(legacy)
        self.plan: xmp_workflow.FilePlan | None = None
        self.snapshot: CatalogSnapshot | None = None
        self.error: str | None = None
        self.processed_count = 0
        self.total_count: int | None = None
        self.rollback_count = 0
        self.rollback_failures: tuple[str, ...] = ()
        self.skipped_count = 0
        self.warning: str | None = None
        self.cancelled = False
        self.cancel_failed = False
        self.control = xmp_workflow.TransferControl()
        self._approval = Event()
        self._approved = False
        self._conflict_event = Event()
        self._conflict_decision: xmp_workflow.ConflictDecision | None = None

    def approve_plan(self, accepted: bool) -> None:
        self._approved = bool(accepted)
        self._approval.set()
        self.control.wake()

    def resolve_conflict(self, action: str | None, apply_all: bool = False) -> None:
        if action is None:
            self.cancel()
            self._conflict_decision = None
        else:
            self._conflict_decision = xmp_workflow.ConflictDecision(action, apply_all)
        self._conflict_event.set()
        self.control.wake()

    def _request_conflict_decision(self, conflict: xmp_workflow.FileConflict) -> xmp_workflow.ConflictDecision:
        self._conflict_decision = None
        self._conflict_event.clear()
        self._emit("file_conflict", conflict=conflict)
        if not self.control.wait_for_event(self._conflict_event):
            raise xmp_workflow.TransferCancelled("同名衝突處理時取消操作")
        if self._conflict_decision is None:
            raise xmp_workflow.TransferCancelled("同名衝突對話框已取消")
        return self._conflict_decision

    def request_pause(self) -> bool:
        accepted = self.control.request_pause()
        self._emit("pause_requested" if accepted else "pause_rejected", state=self.control.snapshot())
        return accepted

    def resume(self) -> bool:
        accepted = self.control.resume()
        self._emit("resume_requested" if accepted else "resume_rejected", state=self.control.snapshot())
        return accepted

    def cancel(self) -> bool:
        accepted = self.control.cancel()
        self._emit("cancel_requested" if accepted else "cancel_rejected", state=self.control.snapshot())
        return accepted

    def _emit(self, event: str, **values: Any) -> None:
        try:
            self.progress.emit({"event": event, **values})
        except Exception:
            # Observers are UI-only and must never alter transaction behavior.
            pass

    def _observe_engine(self, item: dict[str, Any]) -> None:
        event = item.get("event")
        if event == "pair_completed":
            self.processed_count = int(item.get("completed", self.processed_count))
        elif event == "plan_ready":
            self.total_count = int(item.get("total", 0))
        elif event == "rollback_pair_completed":
            self.rollback_count = int(item.get("rolled_back", self.rollback_count + 1))
        elif event == "rollback_completed":
            self.rollback_count = int(item.get("rolled_back", self.rollback_count))
            self.rollback_failures = tuple(str(value) for value in item.get("failures", ()))
        elif event == "replacement_cleanup_warning":
            self.warning = "\n".join(str(value) for value in item.get("paths", ()))
        try:
            self.progress.emit(dict(item))
        except Exception:
            pass

    def run(self) -> None:
        self._emit("preflight_started", operation=self.operation, source_count=len(self.paths))
        try:
            self.control.checkpoint()
            self.plan = xmp_workflow.preview_file_operation(
                self.operation,
                list(self.paths),
                self.catalog,
                self.legacy,
                destination=self.destination,
                conflict_resolver=self._request_conflict_decision,
            )
            self.control.checkpoint()
            self.total_count = len(self.plan.pairs)
            self.skipped_count = len(self.plan.skipped_photos)
            if not self.plan.pairs and self.skipped_count:
                self.snapshot = self.plan.snapshot
                self._emit("operation_skipped", skipped=self.skipped_count)
                return
            needs_confirmation = len(self.plan.pairs) > len(self.plan.photos)
            self._emit(
                "plan_ready", total=self.total_count, sources=len(self.paths),
                skipped=self.skipped_count, needs_confirmation=needs_confirmation, plan=self.plan,
            )
            if needs_confirmation:
                if not self.control.wait_for_event(self._approval) or not self._approved:
                    self.cancelled = True
                    self._emit("operation_cancelled", total=self.total_count)
                    return
            self.snapshot = xmp_workflow.apply_file_operation(
                self.plan,
                self.catalog,
                self.legacy,
                progress=self._observe_engine,
                control=self.control,
            )
            self.processed_count = self.total_count
            self._emit("operation_committed", total=self.total_count, completed=self.processed_count)
        except xmp_workflow.TransferCancelled as exc:
            self.cancelled = True
            self._emit(
                "operation_cancelled", reason=str(exc),
                completed=self.processed_count, total=self.total_count,
                rolled_back=self.rollback_count,
            )
        except Exception as exc:
            self.error = str(exc)
            self.cancel_failed = isinstance(exc, xmp_workflow.TransferCancellationError)
            self._emit(
                "operation_failed",
                error=self.error,
                completed=self.processed_count,
                total=self.total_count,
                rolled_back=self.rollback_count,
                rollback_failures=self.rollback_failures,
            )


class TransferProgressDialog(QDialog):
    """Modal progress/result surface; close and Escape are blocked while work runs."""

    def __init__(
        self,
        operation: str,
        paths: Sequence[Path],
        destination: Path,
        catalog: Path,
        legacy: Path,
        parent: QWidget | None = None,
    ) -> None:
        if operation not in {"copy", "move"}:
            raise ValueError("operation must be 'copy' or 'move'")
        super().__init__(parent)
        self.operation = operation
        self.verb = "搬移" if operation == "move" else "複製"
        self.paths = tuple(Path(path) for path in paths)
        self.destination = Path(destination)
        self._result_ready = False
        self._current_source: Path | None = None
        self._current_target: Path | None = None
        self._failed_source: Path | None = None
        self._failed_target: Path | None = None
        self._phase = "檢查來源與目的地"
        self._failed_phase: str | None = None
        self._byte_rate = ByteRateEstimator()
        self._byte_total = 0
        self._byte_written = 0
        self._byte_scale = 1
        self._byte_active = False
        self._last_control_paused = False
        self._last_control_committing = False
        self._last_control_cancel = False
        self.setWindowTitle(f"正在{self.verb}")
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMinimumSize(520, 320)
        self.resize(580, 380)
        self.setStyleSheet(_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        self.stage_label = QLabel("準備檢查來源與目的地…")
        self.stage_label.setObjectName("transferStage")
        self.stage_label.setWordWrap(True)
        layout.addWidget(self.stage_label)
        self.count_label = QLabel(f"預檢 {len(self.paths)} 個選取檔案")
        self.count_label.setObjectName("transferCount")
        layout.addWidget(self.count_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("transferProgressBar")
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat("%v / %m 項")
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)
        self.byte_progress_bar = QProgressBar()
        self.byte_progress_bar.setObjectName("transferByteProgressBar")
        self.byte_progress_bar.setTextVisible(True)
        self.byte_progress_bar.setFormat("%p%")
        self.byte_progress_bar.hide()
        layout.addWidget(self.byte_progress_bar)
        byte_status_row = QHBoxLayout()
        self.byte_status_label = QLabel()
        self.byte_status_label.setObjectName("transferByteStatus")
        self.byte_status_label.setTextFormat(Qt.TextFormat.PlainText)
        byte_status_row.addWidget(self.byte_status_label, 2)
        self.speed_label = QLabel()
        self.speed_label.setObjectName("transferSpeed")
        self.speed_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        byte_status_row.addWidget(self.speed_label, 1)
        self.eta_label = QLabel()
        self.eta_label.setObjectName("transferEta")
        self.eta_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        byte_status_row.addWidget(self.eta_label, 1)
        layout.addLayout(byte_status_row)
        self.current_label = QLabel("正在檢查檔案")
        self.current_label.setObjectName("transferCurrent")
        self.current_label.setTextFormat(Qt.TextFormat.PlainText)
        self.current_label.setWordWrap(True)
        layout.addWidget(self.current_label)
        self.source_label = QLabel()
        self.source_label.setObjectName("transferPath")
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label.setWordWrap(True)
        self.source_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.source_label)
        self.destination_label = QLabel()
        self.destination_label.setObjectName("transferPath")
        self.destination_label.setTextFormat(Qt.TextFormat.PlainText)
        self.destination_label.setWordWrap(True)
        self.destination_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.destination_label)
        self.error_label = QLabel()
        self.error_label.setObjectName("transferError")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.details = QPlainTextEdit()
        self.details.setObjectName("transferDetails")
        self.details.setReadOnly(True)
        self.details.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.details.hide()
        layout.addWidget(self.details, 1)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.close_button = QPushButton("關閉")
        self.close_button.setObjectName("transferClose")
        self.close_button.setDefault(False)
        self.close_button.hide()
        self.close_button.clicked.connect(self.accept)
        button_row.addWidget(self.close_button)
        self.pause_button = QPushButton("暫停")
        self.pause_button.setObjectName("transferPause")
        self.pause_button.setDefault(False)
        self.pause_button.clicked.connect(self._toggle_pause)
        button_row.insertWidget(0, self.pause_button)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("transferCancel")
        self.cancel_button.setDefault(False)
        self.cancel_button.clicked.connect(self._request_cancel)
        button_row.insertWidget(1, self.cancel_button)
        layout.addLayout(button_row)

        self.worker = TransferWorker(operation, self.paths, self.destination, catalog, legacy, self)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished.connect(self._on_finished)
        self._rate_timer = QTimer(self)
        self._rate_timer.setInterval(250)
        self._rate_timer.timeout.connect(self._refresh_rate_labels)
        self._control_timer = QTimer(self)
        self._control_timer.setInterval(50)
        self._control_timer.timeout.connect(self._refresh_control_state)

    @property
    def snapshot(self) -> CatalogSnapshot | None:
        return self.worker.snapshot

    @property
    def error(self) -> str | None:
        return self.worker.error

    @property
    def processed_count(self) -> int:
        return self.worker.processed_count

    def start(self) -> None:
        self._rate_timer.start()
        self._control_timer.start()
        self.worker.start()

    def _toggle_pause(self) -> None:
        state = self.worker.control.snapshot()
        if state.paused or state.pause_requested:
            if self.worker.resume():
                self.stage_label.setText("正在繼續…")
                self.pause_button.setText("暫停")
                self._reset_rate_after_control()
        elif self.worker.request_pause():
            self.stage_label.setText("正在暫停…")
            self.pause_button.setText("正在暫停…")
            self.pause_button.setEnabled(False)
            self._reset_rate_after_control()

    def _request_cancel(self) -> None:
        if self.worker.cancel():
            self.pause_button.setEnabled(False)
            self.cancel_button.setText("正在取消…")
            self.cancel_button.setEnabled(False)
            self.stage_label.setText("正在取消並回復已完成項目…")
            self.speed_label.clear()
            self.eta_label.clear()

    def _refresh_control_state(self) -> None:
        state = self.worker.control.snapshot()
        if state.rolling_back:
            self.pause_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
            if state.cancel_requested:
                self.cancel_button.setText("正在取消…")
                self.stage_label.setText("正在取消並回復已完成項目…")
        elif state.committing:
            self.pause_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
        elif state.cancel_requested:
            self.pause_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
            self.cancel_button.setText("正在取消…")
            self.stage_label.setText("正在取消並回復已完成項目…")
        elif state.paused:
            if not self._last_control_paused:
                self._reset_rate_after_control()
                self.stage_label.setText("已暫停")
            self.pause_button.setText("繼續")
            self.pause_button.setEnabled(True)
            self.cancel_button.setEnabled(True)
        elif state.pause_requested:
            self.pause_button.setText("正在暫停…")
            self.pause_button.setEnabled(False)
            self.cancel_button.setEnabled(True)
        else:
            if self._last_control_paused:
                self._reset_rate_after_control()
                self.stage_label.setText("正在繼續…")
            self.pause_button.setText("暫停")
            self.pause_button.setEnabled(True)
            self.cancel_button.setEnabled(True)
        self._last_control_paused = state.paused
        self._last_control_committing = state.committing
        self._last_control_cancel = state.cancel_requested

    def _reset_rate_after_control(self) -> None:
        if self._byte_active:
            self._byte_rate.reset(self._byte_written, time.monotonic())
        self.speed_label.clear()
        self.eta_label.clear()

    def reject(self) -> None:
        if self.worker.isRunning() or not self._result_ready:
            return
        super().reject()

    def accept(self) -> None:
        if self.worker.isRunning() or not self._result_ready:
            return
        super().accept()

    def done(self, result: int) -> None:
        if self.worker.isRunning() or not self._result_ready:
            return
        super().done(result)

    def closeEvent(self, event) -> None:
        if self.worker.isRunning() or not self._result_ready:
            event.ignore()
            return
        super().closeEvent(event)

    @Slot(object)
    def _on_progress(self, item: dict[str, Any]) -> None:
        event = item.get("event")
        if event == "preflight_started":
            self._phase = "檢查來源與目的地"
            self.stage_label.setText("檢查來源、目的地與 XMP 關聯…")
            self.current_label.setText("正在檢查檔案")
        elif event == "plan_ready":
            self._phase = "等待確認影像與 XMP 關聯" if item.get("needs_confirmation") else "檔案處理"
            total = int(item.get("total", 0))
            skipped = int(item.get("skipped", 0))
            count_text = f"已處理 0/{total} 項（含 XMP）"
            if skipped:
                count_text += f"；略過 {skipped} 組衝突檔案"
            self.count_label.setText(count_text)
            self.progress_bar.setRange(0, max(1, total))
            self.progress_bar.setValue(0)
            self.progress_bar.show()
            if item.get("needs_confirmation"):
                self.stage_label.setText("請確認影像與 XMP 關聯變更…")
                plan = item.get("plan")
                summary = [f"{source} → {target}" for source, target in plan.pairs] if plan else []
                confirm = FileOperationSummaryDialog(self.verb, summary, self)
                try:
                    accepted = confirm.exec() == QDialog.DialogCode.Accepted
                finally:
                    confirm.deleteLater()
                self.worker.approve_plan(accepted)
            else:
                self.stage_label.setText("檢查完成，準備開始檔案操作…")
        elif event == "file_conflict":
            conflict = item.get("conflict")
            if not isinstance(conflict, xmp_workflow.FileConflict):
                self.worker.resolve_conflict(None)
                return
            dialog = FileConflictDialog(conflict, self)
            try:
                dialog.exec()
                decision = dialog.decision
            finally:
                dialog.deleteLater()
            if decision is None:
                self.worker.resolve_conflict(None)
            else:
                self.worker.resolve_conflict(decision.action, decision.apply_all)
        elif event == "preflight_started_apply":
            self._phase = "再次檢查來源與目的地"
            self.stage_label.setText("再次核對來源、目的地與 XMP 關聯…")
        elif event == "preflight_completed":
            self._phase = f"{self.verb}檔案"
            self.stage_label.setText(f"正在{self.verb}檔案…")
        elif event == "pair_started":
            self._phase = f"{self.verb}檔案"
            self._clear_byte_progress()
            index = int(item.get("index", 0))
            total = int(item.get("total", self.worker.total_count or 0))
            self.stage_label.setText(f"正在{self.verb}檔案…")
            self.count_label.setText(f"已處理 {int(item.get('completed', 0))}/{total} 項（含 XMP）")
            source = Path(item.get("source", ""))
            target = Path(item.get("target", ""))
            self._current_source, self._current_target = source, target
            self.current_label.setText(f"{index}/{total}　{source.name} → {target.name}")
            self.source_label.setText(f"來源：{source.name}")
            self.source_label.setToolTip(str(source))
            self.destination_label.setText(f"目的地：{target.name}")
            self.destination_label.setToolTip(str(target))
        elif event == "pair_completed":
            self.progress_bar.setValue(int(item.get("completed", 0)))
            self.count_label.setText(
                f"已處理 {int(item.get('completed', 0))}/{int(item.get('total', 0))} 項（含 XMP）"
            )
        elif event == "catalog_commit_started":
            self._phase = "儲存評分與標籤"
            self._clear_byte_progress()
            self.stage_label.setText("正在儲存評分與標籤…")
            self._show_last_pair()
        elif event == "catalog_commit_completed":
            self.stage_label.setText("評分與標籤已儲存，正在確認結果…")
            self._show_last_pair()
        elif event == "rollback_started":
            self._failed_phase = self._phase
            self._phase = "回復已處理項目"
            self._clear_byte_progress()
            self._failed_source, self._failed_target = self._current_source, self._current_target
            self.stage_label.setText("操作未完成，正在嘗試回復已處理項目…")
        elif event == "rollback_pair_started":
            source = Path(item.get("source", ""))
            target = Path(item.get("target", ""))
            self.current_label.setText(f"回復：{target.name} → {source.name}")
            self.source_label.setText(f"原路徑：{source.name}")
            self.source_label.setToolTip(str(source))
            self.destination_label.setText(f"已建立路徑：{target.name}")
            self.destination_label.setToolTip(str(target))
        elif event == "rollback_completed":
            self.stage_label.setText("回復流程已結束；請查看結果與詳細路徑。")
        elif event == "file_bytes_started":
            self._start_byte_progress(item)
        elif event in {"file_bytes_progress", "file_bytes_written"}:
            self._update_byte_progress(item)
        elif event == "file_publish_started":
            self._phase = "完成檔案寫入"
            self.stage_label.setText("正在完成寫入…")
            self._byte_active = False
            self._byte_rate.reset(self._byte_written)
            self.speed_label.clear()
            self.eta_label.clear()
            self.byte_status_label.setText("正在完成寫入…")

    @Slot()
    def _on_finished(self) -> None:
        self._rate_timer.stop()
        self._control_timer.stop()
        self._byte_active = False
        self.speed_label.clear()
        self.eta_label.clear()
        self._result_ready = True
        if self.worker.cancelled:
            self.setWindowTitle(f"{self.verb}已取消")
            if self.worker.rollback_count:
                self.stage_label.setText("已取消並完成回復。")
                self.count_label.setText(
                    f"已取消；回復流程完成 {self.worker.rollback_count} 項（含 XMP）"
                )
            else:
                self.stage_label.setText("已取消，未變更檔案。")
                self.count_label.setText(f"未處理檔案；選取 {len(self.paths)} 個檔案")
            self.close_button.show()
            self.pause_button.hide()
            self.cancel_button.hide()
            self.close_button.setFocus()
            return
        if self.worker.skipped_count and self.worker.total_count == 0 and self.worker.error is None:
            self.setWindowTitle("檔案已略過")
            self.stage_label.setText("所有衝突檔案均已略過；沒有修改來源、目的地或評分標記。")
            self.count_label.setText(f"已略過 {self.worker.skipped_count} 組檔案")
            self.current_label.setText("沒有需要傳輸的檔案")
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
            self.progress_bar.hide()
            self.close_button.show()
            self.pause_button.hide()
            self.cancel_button.hide()
            self.close_button.setDefault(True)
            self.close_button.setFocus()
            return
        if self.worker.error is None and self.worker.snapshot is not None:
            total = self.worker.total_count or 0
            self.setWindowTitle(f"{self.verb}完成")
            self.stage_label.setText(f"{self.verb}完成；檔案與評分標籤已儲存。")
            result_count = f"已完成 {total} 項（含 XMP）"
            if self.worker.skipped_count:
                result_count += f"；略過 {self.worker.skipped_count} 組衝突檔案"
            self.count_label.setText(result_count)
            self.progress_bar.setRange(0, max(1, total))
            self.progress_bar.setValue(total)
            if self.worker.warning:
                self.error_label.setText("操作已完成，但有暫存檔未能清除；請查看詳細路徑。")
                self.error_label.show()
                self.details.setPlainText("已提交變更。以下舊目的地備份未能清除：\n" + self.worker.warning)
                self.details.show()
            else:
                self.error_label.hide()
        else:
            self.setWindowTitle("取消未完成" if self.worker.cancel_failed else f"{self.verb}未完成")
            failed_phase = self._failed_phase or self._phase
            if self.worker.cancel_failed:
                self.stage_label.setText("取消未能完成；請查看回復結果與詳細路徑。")
            else:
                self.stage_label.setText(f"{self.verb}未完成（{failed_phase}）")
            if self.worker.total_count is None:
                self.count_label.setText(f"預檢未完成；尚未處理檔案（選取 {len(self.paths)} 個檔案）")
            else:
                total = self.worker.total_count
                done = self.worker.processed_count
                line = f"已處理 {done}/{total} 項（含 XMP）"
                if self.worker.skipped_count:
                    line += f"；略過 {self.worker.skipped_count} 組衝突檔案"
                if done:
                    line += f"；回復流程已執行 {self.worker.rollback_count} 項"
                    if self.worker.rollback_failures:
                        line += f"，回復失敗 {len(self.worker.rollback_failures)} 項"
                    line += "；請核對原路徑與目的地"
                self.count_label.setText(line)
                self.progress_bar.setRange(0, max(1, total))
                self.progress_bar.setValue(min(done, total))
            self._show_failure_context()
            self.error_label.setText("操作未完成；錯誤原因與完整路徑請查看下方詳細資料。")
            self.error_label.show()
            self.details.setPlainText(self._failure_details())
            self.details.show()
        self.close_button.show()
        self.pause_button.hide()
        self.cancel_button.hide()
        self.close_button.setDefault(True)
        self.close_button.setFocus()

    def _failure_details(self) -> str:
        lines = [
            f"發生階段：{self._failed_phase or self._phase}",
            "錯誤：",
            self.worker.error or "未知錯誤",
            "",
            "來源與目的地：",
        ]
        if self.worker.plan is not None:
            pairs = self.worker.plan.pairs
            lines.extend(f"{source}  →  {target}" for source, target in pairs)
        else:
            lines.extend(f"{path}  →  {self.destination / path.name}" for path in self.paths)
        if self.worker.rollback_failures:
            lines.extend(("", "未能回復的項目：", *self.worker.rollback_failures))
        return "\n".join(lines)

    def _start_byte_progress(self, item: dict[str, Any]) -> None:
        self._byte_total = max(0, int(item.get("total_bytes", 0)))
        self._byte_written = 0
        self._byte_rate.reset(0, self._event_time(item))
        self._byte_active = True
        self._byte_scale = self._byte_total if self._byte_total <= 2_000_000_000 else 1_000_000
        self.byte_progress_bar.setRange(0, max(1, self._byte_scale))
        self.byte_progress_bar.setValue(0)
        self.byte_progress_bar.setFormat("0 B / 0 B" if self._byte_total == 0 else "%p%")
        self.byte_progress_bar.show()
        mode = item.get("mode")
        lead = "跨磁碟搬移" if mode == "move-fallback" else "複製"
        self.byte_status_label.setText(f"{lead}：0 B / {_format_bytes(self._byte_total)}")
        self.speed_label.clear()
        self.eta_label.clear()

    def _update_byte_progress(self, item: dict[str, Any]) -> None:
        self._byte_total = max(0, int(item.get("total_bytes", self._byte_total)))
        self._byte_written = min(self._byte_total, max(0, int(item.get("written", 0))))
        if self._byte_total > 0:
            scaled = round(self._byte_written * self._byte_scale / self._byte_total)
            self.byte_progress_bar.setValue(min(self._byte_scale, scaled))
        self.byte_status_label.setText(
            f"{_format_bytes(self._byte_written)} / {_format_bytes(self._byte_total)}"
        )
        self._byte_rate.update(self._byte_written, self._event_time(item))
        rate, _ = self._byte_rate.snapshot(time.monotonic())
        eta = (self._byte_total - self._byte_written) / rate if rate else None
        if rate is not None:
            self.speed_label.setText(f"{_format_bytes(rate)}/s")
            self.eta_label.setText(f"本檔剩餘約 {_format_eta(eta)}" if eta is not None else "")
        else:
            self.speed_label.clear()
            self.eta_label.clear()

    @staticmethod
    def _event_time(item: dict[str, Any]) -> float:
        event_time = item.get("monotonic_time")
        try:
            return float(event_time) if event_time is not None else time.monotonic()
        except (TypeError, ValueError):
            return time.monotonic()

    def _refresh_rate_labels(self) -> None:
        if not self._byte_active:
            return
        state = self.worker.control.snapshot()
        if state.pause_requested or state.paused or state.cancel_requested or state.committing or state.rolling_back:
            self.speed_label.clear()
            self.eta_label.clear()
            return
        rate, _ = self._byte_rate.snapshot()
        if rate is None:
            self.speed_label.clear()
            self.eta_label.clear()
            self.byte_status_label.setText("等待資料寫入…")
            return
        self.speed_label.setText(f"{_format_bytes(rate)}/s")
        remaining = max(0, self._byte_total - self._byte_written)
        self.eta_label.setText(f"本檔剩餘約 {_format_eta(remaining / rate)}")

    def _clear_byte_progress(self) -> None:
        self._byte_active = False
        self._byte_rate.reset(0)
        self.byte_progress_bar.hide()
        self.byte_status_label.clear()
        self.speed_label.clear()
        self.eta_label.clear()

    def _show_last_pair(self) -> None:
        if self._current_source is None or self._current_target is None:
            return
        self.current_label.setText(
            f"最後處理檔案：{self._current_source.name} → {self._current_target.name}"
        )
        self.source_label.setText(f"來源：{self._current_source.name}")
        self.source_label.setToolTip(str(self._current_source))
        self.destination_label.setText(f"目的地：{self._current_target.name}")
        self.destination_label.setToolTip(str(self._current_target))

    def _show_failure_context(self) -> None:
        source = self._failed_source or self._current_source
        target = self._failed_target or self._current_target
        if source is None or target is None:
            return
        self.current_label.setText(f"最後處理檔案：{source.name} → {target.name}")
        self.source_label.setText(f"來源：{source.name}")
        self.source_label.setToolTip(str(source))
        self.destination_label.setText(f"目的地：{target.name}")
        self.destination_label.setToolTip(str(target))
