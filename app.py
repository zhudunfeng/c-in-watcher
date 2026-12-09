"""Qt desktop interface for watching file activity and process write counters."""

from __future__ import annotations

import os
import logging
import ctypes
import sys
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
import time

# 打包运行时将数据与临时目录放在可执行文件旁，源码运行时使用项目目录。
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
# 图标资源目录：冻结运行时由 PyInstaller 将资源放在模块所在的 _internal 目录。
APPLICATION_ICON_PATH = Path(__file__).resolve().parent / "assets" / "app-icon.ico"
# Windows 任务栏标识：将本应用窗口归为独立应用并显示自己的图标。
WINDOWS_APPLICATION_ID = "CDriveWatcher.Desktop"
RUNTIME_DIR = BASE_DIR / "runtime"
RUNTIME_DIR.mkdir(exist_ok=True)
os.environ["TMP"] = str(RUNTIME_DIR)
os.environ["TEMP"] = str(RUNTIME_DIR)
os.environ["TMPDIR"] = str(RUNTIME_DIR)

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from monitor import MonitorThreads
from storage import MonitorStore, StorageOperationError


LOGGER = logging.getLogger("c_drive_watcher.app")


def configureWindowsTaskbar() -> None:
    """设置 Windows 任务栏应用标识，保证源码和冻结运行时均使用独立图标。"""
    try:
        shellLibrary = ctypes.WinDLL("shell32")
        setApplicationId = shellLibrary.SetCurrentProcessExplicitAppUserModelID
        setApplicationId.argtypes = [ctypes.c_wchar_p]
        setApplicationId.restype = ctypes.c_long
        result = setApplicationId(WINDOWS_APPLICATION_ID)
    except (AttributeError, OSError) as error:
        LOGGER.warning("[ICON-002] 无法设置 Windows 任务栏应用标识：%s", error)
        return
    if result != 0:
        LOGGER.warning("[ICON-003] Windows 拒绝设置任务栏应用标识，返回码：%d", result)


def format_bytes(value: int | float) -> str:
    """将字节数格式化为便于阅读的单位文本。"""
    amount = max(0, float(value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


def table_item(text: str, *, muted: bool = False, mono: bool = False) -> QTableWidgetItem:
    """创建不可编辑的表格单元格，并按需要设置弱化色或等宽字体。"""
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    if muted:
        item.setForeground(Qt.GlobalColor.darkGray)
    if mono:
        item.setFont(QFont("Consolas", 9))
    return item


class MetricValue(QWidget):
    def __init__(self, label: str, value: str = "0", parent: QWidget | None = None) -> None:
        """创建带标题和数值的指标控件。"""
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
    def __init__(self) -> None:
        """初始化主窗口、数据存储和自动清理计时器。"""
        super().__init__()
        self.setWindowTitle("C 盘写入监控")
        self.resize(1400, 900)
        self.setMinimumSize(980, 650)
        self.store = MonitorStore(BASE_DIR / "data")
        self.cleanup_settings = self.store.load_cleanup_settings()
        self.monitor: MonitorThreads | None = None
        self.events: deque[dict] = deque(maxlen=1200)
        self.pending_events: list[dict] = []
        self.events_dirty = False
        self.session_event_count = 0
        self.process_rows: list[dict] = []
        self.session_bytes = 0
        self.session_started = False
        self._is_closing = False

        self._build_ui()
        self._apply_style()
        self._refresh_history()
        self.flush_timer = QTimer(self)
        self.flush_timer.setInterval(700)
        self.flush_timer.timeout.connect(self._flush_events)
        self.flush_timer.start()
        self.cleanup_timer = QTimer(self)
        # 使用短周期检查到期时间，支持较长的小时级配置并避免 Qt 毫秒间隔溢出。
        self.cleanup_timer.setInterval(60_000)
        self.cleanup_timer.timeout.connect(self._auto_cleanup)
        self.cleanup_timer.start()
        QTimer.singleShot(1200, self._auto_cleanup)
        self.set_status("idle", "未开始")

    def _build_ui(self) -> None:
        """构建实时监控、历史统计和记录瘦身界面。"""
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

        cleanup_controls = QHBoxLayout()
        self.cleanup_enabled = QCheckBox("启用自动清理")
        self.cleanup_enabled.setChecked(bool(self.cleanup_settings["enabled"]))
        self.cleanup_enabled.setToolTip("启用后，程序会按执行间隔自动删除超过保留天数的历史记录。")
        cleanup_controls.addWidget(self.cleanup_enabled)
        cleanup_controls.addWidget(QLabel("保留天数"))
        self.retention_days_spin = QSpinBox()
        self.retention_days_spin.setRange(1, 3650)
        self.retention_days_spin.setValue(int(self.cleanup_settings["retention_days"]))
        self.retention_days_spin.setSuffix(" 天")
        self.retention_days_spin.setToolTip("只保留最近指定天数的文件事件和进程写入统计，范围为 1 到 3650 天。")
        cleanup_controls.addWidget(self.retention_days_spin)
        cleanup_controls.addWidget(QLabel("自动清理间隔"))
        self.cleanup_interval_spin = QSpinBox()
        self.cleanup_interval_spin.setRange(1, 720)
        self.cleanup_interval_spin.setValue(int(self.cleanup_settings["interval_hours"]))
        self.cleanup_interval_spin.setSuffix(" 小时")
        self.cleanup_interval_spin.setToolTip("自动清理检查间隔，范围为 1 到 720 小时；到期后执行一次清理。")
        cleanup_controls.addWidget(self.cleanup_interval_spin)
        self.save_cleanup_button = QPushButton("保存清理设置")
        self.save_cleanup_button.setToolTip("保存保留天数、自动开关和执行间隔。")
        self.save_cleanup_button.clicked.connect(self._save_cleanup_settings)
        cleanup_controls.addWidget(self.save_cleanup_button)
        self.cleanup_now_button = QPushButton("立即清理")
        self.cleanup_now_button.setToolTip("立即清理超过保留天数的文件事件和进程写入统计。")
        self.cleanup_now_button.clicked.connect(self._cleanup_now)
        cleanup_controls.addWidget(self.cleanup_now_button)
        cleanup_controls.addStretch(1)
        history_layout.addLayout(cleanup_controls)
        self.cleanup_status = QLabel()
        self.cleanup_status.setObjectName("subtleText")
        history_layout.addWidget(self.cleanup_status)
        self.history_table = QTableWidget(0, 2)
        self.history_table.setHorizontalHeaderLabels(["进程", "累计观测写入"])
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.horizontalHeader().setStretchLastSection(True)
        self.history_table.setColumnWidth(0, 280)
        history_layout.addWidget(self.history_table, 1)
        self.tabs.addTab(self.history_tab, "历史统计与导出")
        self._update_cleanup_status()

        footnote = QLabel(
            "文件事件不包含写入 PID；进程计数覆盖全部目标路径，可能关联项按高写入进程当前打开路径匹配。"
        )
        footnote.setObjectName("footnote")
        root_layout.addWidget(self.tabs, 1)
        root_layout.addWidget(footnote)
        self.setCentralWidget(root)

    def _apply_style(self) -> None:
        """应用统一的桌面界面样式。"""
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
        """打开目录选择框并更新监控目录输入框。"""
        root = QFileDialog.getExistingDirectory(self, "选择监控目录", self.root_input.text() or "C:\\")
        if root:
            self.root_input.setText(root)

    def _start(self) -> None:
        """校验目录并启动文件事件和进程采集线程。"""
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
        """停止监控线程并刷新历史统计。"""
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
        """接收文件事件并加入实时列表和待保存队列。"""
        self.events.appendleft(event)
        self.pending_events.append(event)
        self.events_dirty = True
        self.session_event_count += 1
        self.event_metric.value.setText(f"{self.session_event_count:,}")

    def _on_process_snapshot(self, rows: list[dict]) -> None:
        """接收进程采样结果，刷新指标并保存历史累计数据。"""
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
        """接收采集线程状态并更新窗口状态指示器。"""
        self.set_status(state, message)

    def set_status(self, state: str, message: str) -> None:
        """按照采集状态设置颜色和提示文本。"""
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
        """根据筛选条件渲染最近的文件系统事件。"""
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
        """根据筛选条件渲染进程写入采样结果。"""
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
        """将待保存文件事件写入 SQLite，并刷新实时事件表。"""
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
        """刷新历史统计页中的数量、汇总和进程排行。"""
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

    def _update_cleanup_status(self, message: str | None = None) -> None:
        """更新记录瘦身状态文字，展示自动开关和最近一次执行时间。"""
        if message:
            self.cleanup_status.setText(message)
            return
        last_cleanup_at = float(self.cleanup_settings.get("last_cleanup_at", 0.0))
        if last_cleanup_at:
            last_text = datetime.fromtimestamp(last_cleanup_at).strftime("%Y-%m-%d %H:%M:%S")
            self.cleanup_status.setText(
                f"自动清理：{'已启用' if self.cleanup_settings['enabled'] else '已停用'}    |    最近执行：{last_text}"
            )
        else:
            self.cleanup_status.setText(
                f"自动清理：{'已启用' if self.cleanup_settings['enabled'] else '已停用'}    |    尚未执行清理"
            )

    def _save_cleanup_settings(self) -> None:
        """保存记录瘦身配置并重新应用自动清理计时器。"""
        settings = {
            "enabled": self.cleanup_enabled.isChecked(),
            "interval_hours": self.cleanup_interval_spin.value(),
            "retention_days": self.retention_days_spin.value(),
            "last_cleanup_at": self.cleanup_settings.get("last_cleanup_at", 0.0),
        }
        try:
            self.store.save_cleanup_settings(settings)
            self.cleanup_settings = settings
            self._configure_cleanup_timer()
            self._update_cleanup_status("记录瘦身设置已保存。")
            LOGGER.info(
                "[CONFIG-OK] 已保存记录瘦身配置：自动清理=%s，保留=%d 天，间隔=%d 小时",
                "开启" if settings["enabled"] else "关闭",
                settings["retention_days"],
                settings["interval_hours"],
            )
        except StorageOperationError as exc:
            LOGGER.error("[%s] %s", exc.error_code, exc.message)
            self._update_cleanup_status(f"保存失败：{exc}")
            QMessageBox.warning(self, "保存失败", str(exc))

    def _configure_cleanup_timer(self) -> None:
        """根据当前配置启停自动清理检查计时器。"""
        self.cleanup_timer.stop()
        if self.cleanup_settings.get("enabled", True):
            self.cleanup_timer.start()

    def _auto_cleanup(self) -> None:
        """检查自动清理是否到期，到期后执行记录瘦身。"""
        if self._is_closing:
            return
        if not self.cleanup_settings.get("enabled", True):
            return
        last_cleanup_at = float(self.cleanup_settings.get("last_cleanup_at", 0.0))
        interval_seconds = int(self.cleanup_settings.get("interval_hours", 24)) * 60 * 60
        if last_cleanup_at and time.time() - last_cleanup_at < interval_seconds:
            return
        self._execute_cleanup(manual=False)

    def _cleanup_now(self) -> None:
        """响应立即清理按钮，执行一次手动记录瘦身。"""
        self._execute_cleanup(manual=True)

    def _execute_cleanup(self, manual: bool) -> None:
        """保存待写入事件后执行清理，并刷新界面和自动清理时间戳。"""
        self._flush_events()
        try:
            result = self.store.cleanup_records(int(self.cleanup_settings["retention_days"]))
            cleanup_at = time.time()
            self.cleanup_settings["last_cleanup_at"] = cleanup_at
            self.store.save_cleanup_settings(self.cleanup_settings)
            self._refresh_history()
            self._update_cleanup_status(
                "清理完成：删除文件事件 %d 条，进程统计 %d 条，释放 %s。"
                % (
                    result["deleted_file_events"],
                    result["deleted_process_rows"],
                    format_bytes(result["freed_bytes"]),
                )
            )
            if manual:
                QMessageBox.information(self, "清理完成", self.cleanup_status.text())
        except StorageOperationError as exc:
            LOGGER.error("[%s] %s", exc.error_code, exc.message)
            self._update_cleanup_status(f"清理失败：{exc}")
            if manual:
                QMessageBox.warning(self, "清理失败", str(exc))

    def _export(self) -> None:
        """将历史文件事件导出到项目 exports 目录并提示结果。"""
        self._flush_events()
        output = self.store.export_csv(BASE_DIR / "exports")
        QMessageBox.information(self, "导出完成", f"文件事件已导出到：\n{output}")

    def closeEvent(self, event) -> None:
        """关闭窗口前停止采集、刷新缓存并关闭数据库。"""
        self._is_closing = True
        if self.monitor:
            self.monitor.stop()
            self.monitor = None
        self.flush_timer.stop()
        self.cleanup_timer.stop()
        self._flush_events()
        self.store.close()
        super().closeEvent(event)


def main() -> int:
    """启动 Windows Qt 应用并配置项目目录内的运行日志。"""
    if os.name != "nt":
        print("此工具使用 Windows 文件系统通知，只能在 Windows 上运行。", file=sys.stderr)
        return 2
    logging.basicConfig(
        filename=str(RUNTIME_DIR / "app.log"),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        encoding="utf-8",
    )
    LOGGER.info("应用启动")
    configureWindowsTaskbar()
    app = QApplication(sys.argv)
    app.setApplicationName("C 盘写入监控")
    applicationIcon = QIcon(str(APPLICATION_ICON_PATH))
    # 主动解码以识别缺失或损坏的资源，避免构建启动检查漏掉空白图标。
    if applicationIcon.pixmap(32, 32).isNull():
        LOGGER.error("[ICON-001] 应用图标加载失败：%s", APPLICATION_ICON_PATH)
        if "--smoke-test" in sys.argv:
            return 3
    else:
        app.setWindowIcon(applicationIcon)
        LOGGER.info("应用图标已加载：%s", APPLICATION_ICON_PATH)
    window = MainWindow()
    window.setWindowIcon(applicationIcon)
    window.show()
    if "--smoke-test" in sys.argv:
        QTimer.singleShot(900, window.close)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
