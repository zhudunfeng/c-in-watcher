"""Qt desktop interface for watching file activity and process write counters."""

from __future__ import annotations

import os
import sys
from collections import defaultdict, deque
from pathlib import Path

# 打包运行时将数据与临时目录放在可执行文件旁，源码运行时使用项目目录。
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RUNTIME_DIR = BASE_DIR / "runtime"
RUNTIME_DIR.mkdir(exist_ok=True)
os.environ["TMP"] = str(RUNTIME_DIR)
os.environ["TEMP"] = str(RUNTIME_DIR)
os.environ["TMPDIR"] = str(RUNTIME_DIR)

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from monitor import MonitorThreads
from storage import MonitorStore


def format_bytes(value: int | float) -> str:
    amount = max(0, float(value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


def table_item(text: str, *, muted: bool = False, mono: bool = False) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    if muted:
        item.setForeground(Qt.GlobalColor.darkGray)
    if mono:
        item.setFont(QFont("Consolas", 9))
    return item


class MetricValue(QWidget):
    def __init__(self, label: str, value: str = "0", parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 20, 4)
        layout.setSpacing(2)
        self.caption = QLabel(label)
        self.caption.setObjectName("metricCaption")
        self.value = QLabel(value)
        self.value.setObjectName("metricValue")
        layout.addWidget(self.caption)
        layout.addWidget(self.value)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("C 盘写入监控")
        self.resize(1400, 900)
        self.setMinimumSize(980, 650)
        self.store = MonitorStore(BASE_DIR / "data")
        self.monitor: MonitorThreads | None = None
        self.events: deque[dict] = deque(maxlen=1200)
        self.pending_events: list[dict] = []
        self.events_dirty = False
        self.session_event_count = 0
        self.process_rows: list[dict] = []
        self.session_bytes = 0
        self.session_started = False

        self._build_ui()
        self._apply_style()
        self._refresh_history()
        self.flush_timer = QTimer(self)
        self.flush_timer.setInterval(700)
        self.flush_timer.timeout.connect(self._flush_events)
        self.flush_timer.start()
        self.set_status("idle", "未开始")

    def _build_ui(self) -> None:
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(20, 16, 20, 12)
        root_layout.setSpacing(12)

        header = QHBoxLayout()
        title_block = QVBoxLayout()
        title = QLabel("C 盘写入监控")
        title.setObjectName("pageTitle")
        subtitle = QLabel("文件系统事件与进程 I/O 计数")
        subtitle.setObjectName("subtleText")
        title_block.addWidget(title)
        title_block.addWidget(subtitle)
        header.addLayout(title_block)
        header.addStretch(1)
        self.status_dot = QLabel("●")
        self.status_dot.setObjectName("statusDot")
        self.status_text = QLabel("未开始")
        header.addWidget(self.status_dot)
        header.addWidget(self.status_text)
        root_layout.addLayout(header)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        controls.addWidget(QLabel("监控目录"))
        self.root_input = QLineEdit("C:\\")
        self.root_input.setMinimumHeight(36)
        self.root_input.setPlaceholderText("例如 C:\\")
        controls.addWidget(self.root_input, 1)
        self.browse_button = QPushButton("选择目录…")
        self.browse_button.setMinimumHeight(36)
        self.browse_button.clicked.connect(self._browse_root)
        controls.addWidget(self.browse_button)
        self.start_button = QPushButton("开始监控")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setMinimumHeight(36)
        self.start_button.clicked.connect(self._start)
        controls.addWidget(self.start_button)
        self.stop_button = QPushButton("停止")
        self.stop_button.setMinimumHeight(36)
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop)
        controls.addWidget(self.stop_button)
        root_layout.addLayout(controls)

        metric_line = QFrame()
        metric_line.setObjectName("metricLine")
        metric_layout = QHBoxLayout(metric_line)
        metric_layout.setContentsMargins(4, 2, 4, 2)
        metric_layout.setSpacing(0)
        self.rate_metric = MetricValue("当前进程写入速率", "0 B/s")
        self.session_metric = MetricValue("本次监控进程写入", "0 B")
        self.event_metric = MetricValue("本次文件系统事件", "0")
        self.saved_metric = MetricValue("历史事件记录", str(self.store.file_event_count()))
        for metric in (self.rate_metric, self.session_metric, self.event_metric, self.saved_metric):
            metric_layout.addWidget(metric)
        root_layout.addWidget(metric_line)

        self.tabs = QTabWidget()
        self.live_tab = QWidget()
        live_layout = QVBoxLayout(self.live_tab)
        live_layout.setContentsMargins(0, 6, 0, 0)
        live_layout.setSpacing(8)

        filters = QHBoxLayout()
        self.event_filter = QLineEdit()
        self.event_filter.setPlaceholderText("筛选文件路径或动作")
        self.event_filter.setClearButtonEnabled(True)
        self.event_filter.textChanged.connect(self._render_events)
        self.process_filter = QLineEdit()
        self.process_filter.setPlaceholderText("筛选进程名、PID 或路径")
        self.process_filter.setClearButtonEnabled(True)
        self.process_filter.textChanged.connect(self._render_processes)
        filters.addWidget(self.event_filter, 1)
        filters.addWidget(self.process_filter, 1)
        live_layout.addLayout(filters)

        splitter = QSplitter(Qt.Orientation.Vertical)
        event_group = QWidget()
        event_layout = QVBoxLayout(event_group)
        event_layout.setContentsMargins(0, 0, 0, 0)
        event_heading = QHBoxLayout()
        event_title = QLabel("文件系统事件")
        event_title.setObjectName("sectionTitle")
        event_note = QLabel("当前文件大小；关联进程仅为排查线索")
        event_note.setObjectName("subtleText")
        event_heading.addWidget(event_title)
        event_heading.addStretch(1)
        event_heading.addWidget(event_note)
        event_layout.addLayout(event_heading)
        self.event_table = QTableWidget(0, 5)
        self.event_table.setHorizontalHeaderLabels(["时间", "动作", "文件当前大小", "可能关联进程", "路径"])
        self.event_table.setAlternatingRowColors(True)
        self.event_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.event_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.event_table.verticalHeader().setVisible(False)
        self.event_table.horizontalHeader().setStretchLastSection(True)
        self.event_table.setColumnWidth(0, 90)
        self.event_table.setColumnWidth(1, 110)
        self.event_table.setColumnWidth(2, 120)
        self.event_table.setColumnWidth(3, 180)
        event_layout.addWidget(self.event_table)
        splitter.addWidget(event_group)

        process_group = QWidget()
        process_layout = QVBoxLayout(process_group)
        process_layout.setContentsMargins(0, 0, 0, 0)
        process_heading = QHBoxLayout()
        process_title = QLabel("进程 I/O 写入统计")
        process_title.setObjectName("sectionTitle")
        process_note = QLabel("进程级计数覆盖所有位置，约每 5 秒采样；打开文件仅抽样高写入进程")
        process_note.setObjectName("subtleText")
        process_heading.addWidget(process_title)
        process_heading.addStretch(1)
        process_heading.addWidget(process_note)
        process_layout.addLayout(process_heading)
        self.process_table = QTableWidget(0, 6)
        self.process_table.setHorizontalHeaderLabels(
            ["进程", "PID", "写入速率", "本次监控写入", "抽样到的目录内打开文件", "可执行文件"]
        )
        self.process_table.setAlternatingRowColors(True)
        self.process_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.process_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.process_table.verticalHeader().setVisible(False)
        self.process_table.horizontalHeader().setStretchLastSection(True)
        self.process_table.setColumnWidth(0, 170)
        self.process_table.setColumnWidth(1, 75)
        self.process_table.setColumnWidth(2, 115)
        self.process_table.setColumnWidth(3, 145)
        self.process_table.setColumnWidth(4, 370)
        process_layout.addWidget(self.process_table)
        splitter.addWidget(process_group)
        splitter.setSizes([430, 310])
        live_layout.addWidget(splitter, 1)
        self.tabs.addTab(self.live_tab, "实时监控")

        self.history_tab = QWidget()
        history_layout = QVBoxLayout(self.history_tab)
        history_layout.setContentsMargins(0, 10, 0, 0)
        history_heading = QHBoxLayout()
        history_title = QLabel("已保存统计")
        history_title.setObjectName("sectionTitle")
        history_heading.addWidget(history_title)
        history_heading.addStretch(1)
        self.export_button = QPushButton("导出文件事件 CSV")
        self.export_button.clicked.connect(self._export)
        history_heading.addWidget(self.export_button)
        history_layout.addLayout(history_heading)
        self.history_summary = QLabel()
        self.history_summary.setObjectName("subtleText")
        history_layout.addWidget(self.history_summary)
        self.history_table = QTableWidget(0, 2)
        self.history_table.setHorizontalHeaderLabels(["进程", "累计观测写入"])
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.horizontalHeader().setStretchLastSection(True)
        self.history_table.setColumnWidth(0, 280)
        history_layout.addWidget(self.history_table, 1)
        self.tabs.addTab(self.history_tab, "历史统计与导出")

        footnote = QLabel(
            "文件事件不包含写入 PID；进程计数覆盖全部目标路径，可能关联项按高写入进程当前打开路径匹配。"
        )
        footnote.setObjectName("footnote")
        root_layout.addWidget(self.tabs, 1)
        root_layout.addWidget(footnote)
        self.setCentralWidget(root)

    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QWidget { background: #f5f7f8; color: #18252c; font-family: 'Microsoft YaHei UI', 'Segoe UI'; font-size: 10pt; }
            QMainWindow { background: #f5f7f8; }
            QLabel#pageTitle { font-size: 20pt; font-weight: 650; color: #12252b; }
            QLabel#sectionTitle { font-size: 11pt; font-weight: 650; color: #19323a; }
            QLabel#subtleText, QLabel#metricCaption { color: #52656c; font-size: 9pt; }
            QLabel#metricValue { color: #126b64; font-size: 17pt; font-weight: 650; }
            QLabel#footnote { color: #42565d; font-size: 9pt; padding-top: 4px; }
            QLabel#statusDot { color: #89989d; font-size: 13pt; }
            QFrame#metricLine { background: #e9f0ef; border-top: 1px solid #d0ddda; border-bottom: 1px solid #d0ddda; }
            QLineEdit { background: #ffffff; border: 1px solid #bccacb; border-radius: 4px; padding: 6px 8px; selection-background-color: #167d75; }
            QLineEdit:focus { border: 2px solid #167d75; padding: 5px 7px; }
            QPushButton { background: #ffffff; border: 1px solid #b5c5c7; border-radius: 4px; padding: 7px 13px; color: #203239; }
            QPushButton:hover { background: #e9f2f1; border-color: #5e9992; }
            QPushButton:pressed { background: #d8e8e5; }
            QPushButton:disabled { color: #79878b; background: #eef1f1; }
            QPushButton#primaryButton { color: #ffffff; background: #126b64; border-color: #126b64; font-weight: 600; }
            QPushButton#primaryButton:hover { background: #0d5953; }
            QTabWidget::pane { border: 1px solid #cbd6d7; background: #ffffff; }
            QTabBar::tab { background: #e9eeee; padding: 8px 16px; border: 1px solid #cad4d4; border-bottom: none; }
            QTabBar::tab:selected { background: #ffffff; color: #126b64; font-weight: 600; }
            QTableWidget { background: #ffffff; alternate-background-color: #f2f6f6; border: 1px solid #cbd6d7; gridline-color: #dce4e4; selection-background-color: #d8ece9; selection-color: #102c2a; }
            QHeaderView::section { background: #e8eeee; color: #294047; border: none; border-right: 1px solid #d2dddd; border-bottom: 1px solid #cbd6d7; padding: 7px; font-weight: 600; }
            QSplitter::handle { background: #d8e0e0; height: 6px; }
            """
        )

    def _browse_root(self) -> None:
        root = QFileDialog.getExistingDirectory(self, "选择监控目录", self.root_input.text() or "C:\\")
        if root:
            self.root_input.setText(root)

    def _start(self) -> None:
        root = os.path.abspath(self.root_input.text().strip())
        if not os.path.isdir(root):
            QMessageBox.warning(self, "目录无效", "请选择一个存在且可访问的目录。")
            return
        if os.path.splitdrive(root)[0].casefold() != "c:":
            QMessageBox.warning(self, "监控范围无效", "请选择 C 盘根目录或其下的一个目录。")
            return
        if self.monitor:
            return
        self.root_input.setText(root)
        self.events.clear()
        self.pending_events.clear()
        self.session_event_count = 0
        self.process_rows.clear()
        self.session_bytes = 0
        self.session_started = True
        self._render_events()
        self._render_processes()
        self.monitor = MonitorThreads(
            root,
            self._on_file_event,
            self._on_process_snapshot,
            self._on_status,
            excluded_paths=[str(BASE_DIR)],
        )
        self.monitor.start()
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.root_input.setEnabled(False)
        self.browse_button.setEnabled(False)
        self.rate_metric.value.setText("0 B/s")
        self.session_metric.value.setText("0 B")
        self.event_metric.value.setText("0")
        self.set_status("starting", "正在启动")

    def _stop(self) -> None:
        if self.monitor:
            self.monitor.stop()
            self.monitor = None
        self._flush_events()
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.root_input.setEnabled(True)
        self.browse_button.setEnabled(True)
        self.set_status("idle", "已停止")
        self._refresh_history()

    def _on_file_event(self, event: dict) -> None:
        self.events.appendleft(event)
        self.pending_events.append(event)
        self.events_dirty = True
        self.session_event_count += 1
        self.event_metric.value.setText(f"{self.session_event_count:,}")

    def _on_process_snapshot(self, rows: list[dict]) -> None:
        self.process_rows = rows
        self.session_bytes += sum(row["write_delta"] for row in rows)
        total_rate = sum(row["write_rate"] for row in rows)
        self.rate_metric.value.setText(f"{format_bytes(total_rate)}/s")
        self.session_metric.value.setText(format_bytes(self.session_bytes))
        self._render_processes()
        self._render_events()
        self.store.save_process_rows(rows)
        self._refresh_history()

    def _on_status(self, state: str, message: str) -> None:
        self.set_status(state, message)

    def set_status(self, state: str, message: str) -> None:
        colors = {
            "watching": "#159447",
            "sampling": "#167d75",
            "starting": "#c18417",
            "warning": "#c18417",
            "error": "#c53e3e",
            "stopped": "#879599",
            "idle": "#879599",
        }
        self.status_dot.setStyleSheet(f"color: {colors.get(state, '#879599')};")
        self.status_text.setText(message)

    def _render_events(self) -> None:
        query = self.event_filter.text().strip().casefold() if hasattr(self, "event_filter") else ""
        rows = [
            event
            for event in self.events
            if not query or query in event["path"].casefold() or query in event["action"].casefold()
        ]
        rows = rows[:200]
        candidate_map: dict[str, list[str]] = defaultdict(list)
        for process in self.process_rows:
            if process["write_rate"] <= 0:
                continue
            label = f"{process['name']} ({process['pid']})"
            for path in process["open_paths"]:
                candidate_map[path.casefold()].append(label)
        self.event_table.setUpdatesEnabled(False)
        self.event_table.setRowCount(len(rows))
        for row, event in enumerate(rows):
            self.event_table.setItem(row, 0, table_item(event["time"]))
            self.event_table.setItem(row, 1, table_item(event["action"]))
            size_text = "—" if event["is_dir"] else format_bytes(event["size"])
            self.event_table.setItem(row, 2, table_item(size_text, muted=True))
            labels = candidate_map.get(event["path"].casefold(), [])
            candidate_text = ", ".join(labels[:2])
            if len(labels) > 2:
                candidate_text += f" +{len(labels) - 2}"
            candidate_item = table_item(candidate_text or "—", muted=not candidate_text)
            if labels:
                candidate_item.setToolTip(
                    "\n".join(labels)
                    + "\n仅按当前打开文件与进程写入增量匹配，不能证明实际写入归属。"
                )
            self.event_table.setItem(row, 3, candidate_item)
            self.event_table.setItem(row, 4, table_item(event["path"], mono=True))
        self.event_table.setUpdatesEnabled(True)

    def _render_processes(self) -> None:
        query = self.process_filter.text().strip().casefold() if hasattr(self, "process_filter") else ""
        rows = [
            row
            for row in self.process_rows
            if not query
            or query in row["name"].casefold()
            or query in str(row["pid"])
            or query in row["exe"].casefold()
            or any(query in path.casefold() for path in row["open_paths"])
        ]
        rows = rows[:200]
        self.process_table.setUpdatesEnabled(False)
        self.process_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            self.process_table.setItem(index, 0, table_item(row["name"]))
            self.process_table.setItem(index, 1, table_item(str(row["pid"]), muted=True))
            self.process_table.setItem(index, 2, table_item(f"{format_bytes(row['write_rate'])}/s"))
            self.process_table.setItem(index, 3, table_item(format_bytes(row["write_total"])))
            open_paths = row["open_paths"]
            open_path = open_paths[0] if open_paths else ""
            if len(open_paths) > 1:
                open_path += f"  (+{len(open_paths) - 1})"
            if row.get("access_denied") and not open_path:
                open_path = "部分信息不可访问"
            open_item = table_item(open_path or "—", muted=not open_path, mono=bool(open_path))
            if open_paths:
                open_item.setToolTip("\n".join(open_paths))
            self.process_table.setItem(index, 4, open_item)
            self.process_table.setItem(index, 5, table_item(row["exe"] or "—", muted=not row["exe"], mono=True))
        self.process_table.setUpdatesEnabled(True)

    def _flush_events(self) -> None:
        if self.pending_events:
            batch, self.pending_events = self.pending_events, []
            self.store.save_file_events(batch)
            self.saved_metric.value.setText(f"{self.store.file_event_count():,}")
            if self.tabs.currentWidget() == self.history_tab:
                self._refresh_history()
        if self.events_dirty:
            self.events_dirty = False
            self._render_events()

    def _refresh_history(self) -> None:
        if not hasattr(self, "history_table"):
            return
        count = self.store.file_event_count()
        process_bytes = self.store.process_total_bytes()
        self.saved_metric.value.setText(f"{count:,}")
        self.history_summary.setText(
            f"文件事件：{count:,} 条    |    已观察到的进程写入：{format_bytes(process_bytes)}    |    数据库：{self.store.path}"
        )
        top = self.store.top_processes()
        self.history_table.setRowCount(len(top))
        for row, (name, amount) in enumerate(top):
            self.history_table.setItem(row, 0, table_item(name))
            self.history_table.setItem(row, 1, table_item(format_bytes(amount)))

    def _export(self) -> None:
        self._flush_events()
        output = self.store.export_csv(BASE_DIR / "exports")
        QMessageBox.information(self, "导出完成", f"文件事件已导出到：\n{output}")

    def closeEvent(self, event) -> None:
        if self.monitor:
            self.monitor.stop()
            self.monitor = None
        self.flush_timer.stop()
        self._flush_events()
        self.store.close()
        super().closeEvent(event)


def main() -> int:
    if os.name != "nt":
        print("此工具使用 Windows 文件系统通知，只能在 Windows 上运行。", file=sys.stderr)
        return 2
    app = QApplication(sys.argv)
    app.setApplicationName("C 盘写入监控")
    window = MainWindow()
    window.show()
    if "--smoke-test" in sys.argv:
        QTimer.singleShot(900, window.close)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
