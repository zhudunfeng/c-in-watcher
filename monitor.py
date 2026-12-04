"""Windows file change and process I/O collectors used by the Qt front end."""

from __future__ import annotations

import ctypes
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psutil
from PySide6.QtCore import QThread, Signal


if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _kernel32.CancelIoEx.restype = wintypes.BOOL
    _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
    _kernel32.GetOverlappedResult.restype = wintypes.BOOL
    _kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.ResetEvent.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
    _FILE_NOTIFY_CHANGE_DIR_NAME = 0x00000002
    _FILE_NOTIFY_CHANGE_SIZE = 0x00000008
    _FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
    _FILE_NOTIFY_CHANGE_CREATION = 0x00000040
    _ERROR_OPERATION_ABORTED = 995
    _ERROR_NOTIFY_ENUM_DIR = 1022
    _ERROR_IO_PENDING = 997
    _WAIT_OBJECT_0 = 0
    _WAIT_TIMEOUT = 0x102
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _normalise_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _is_under(path: str, root: str) -> bool:
    normalised_path = _normalise_path(path)
    normalised_root = _normalise_path(root).rstrip("\\/")
    return normalised_path == normalised_root or normalised_path.startswith(normalised_root + os.sep)


@dataclass(slots=True)
class ProcessRow:
    pid: int
    name: str
    exe: str
    write_total: int
    write_rate: int
    write_delta: int
    create_time: float
    open_paths: list[str]
    access_denied: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "name": self.name,
            "exe": self.exe,
            "write_total": self.write_total,
            "write_rate": self.write_rate,
            "write_delta": self.write_delta,
            "create_time": self.create_time,
            "open_paths": list(self.open_paths),
            "access_denied": self.access_denied,
        }


class FileWatcherThread(QThread):
    """Reads the Windows change journal notification stream for a whole tree."""

    event_signal = Signal(object)
    status_signal = Signal(str, str)

    def __init__(self, root: str, excluded_paths: list[str] | None = None, parent=None):
        super().__init__(parent)
        self.root = os.path.abspath(root)
        self.excluded_paths = [_normalise_path(path) for path in (excluded_paths or [])]
        self._stop_event = threading.Event()
        self._handle = None
        self._event_handle = None

    def stop(self) -> None:
        self._stop_event.set()
        if self._handle and os.name == "nt":
            _kernel32.CancelIoEx(self._handle, None)

    def _open(self):
        if os.name != "nt":
            raise OSError("文件系统监控仅支持 Windows")
        handle = _kernel32.CreateFileW(
            self.root,
            _FILE_LIST_DIRECTORY,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OVERLAPPED,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            error = ctypes.get_last_error()
            raise OSError(error, ctypes.FormatError(error), self.root)
        return handle

    def run(self) -> None:
        buffer = ctypes.create_string_buffer(128 * 1024)
        try:
            self._handle = self._open()
            self._event_handle = _kernel32.CreateEventW(None, True, False, None)
            if not self._event_handle:
                error = ctypes.get_last_error()
                raise OSError(error, ctypes.FormatError(error))
            self.status_signal.emit("watching", f"正在监听 {self.root}")
            flags = (
                _FILE_NOTIFY_CHANGE_FILE_NAME
                | _FILE_NOTIFY_CHANGE_DIR_NAME
                | _FILE_NOTIFY_CHANGE_SIZE
                | _FILE_NOTIFY_CHANGE_LAST_WRITE
                | _FILE_NOTIFY_CHANGE_CREATION
            )
            while not self._stop_event.is_set():
                returned = wintypes.DWORD(0)
                overlapped = _Overlapped()
                overlapped.hEvent = self._event_handle
                _kernel32.ResetEvent(self._event_handle)
                ok = _kernel32.ReadDirectoryChangesW(
                    self._handle,
                    buffer,
                    len(buffer),
                    True,
                    flags,
                    None,
                    ctypes.byref(overlapped),
                    None,
                )
                if not ok:
                    error = ctypes.get_last_error()
                    if error != _ERROR_IO_PENDING:
                        if self._stop_event.is_set() or error == _ERROR_OPERATION_ABORTED:
                            break
                        if error == _ERROR_NOTIFY_ENUM_DIR:
                            self.status_signal.emit("warning", "通知缓存溢出，正在继续监听")
                            continue
                        raise OSError(error, ctypes.FormatError(error), self.root)
                while True:
                    wait_result = _kernel32.WaitForSingleObject(self._event_handle, 250)
                    if wait_result == _WAIT_OBJECT_0:
                        break
                    if wait_result != _WAIT_TIMEOUT:
                        error = ctypes.get_last_error()
                        raise OSError(error, ctypes.FormatError(error), self.root)
                    if self._stop_event.is_set():
                        _kernel32.CancelIoEx(self._handle, ctypes.byref(overlapped))
                if self._stop_event.is_set():
                    _kernel32.GetOverlappedResult(
                        self._handle, ctypes.byref(overlapped), ctypes.byref(returned), False
                    )
                    break
                if not _kernel32.GetOverlappedResult(
                    self._handle, ctypes.byref(overlapped), ctypes.byref(returned), False
                ):
                    error = ctypes.get_last_error()
                    if error == _ERROR_OPERATION_ABORTED:
                        break
                    if error == _ERROR_NOTIFY_ENUM_DIR:
                        self.status_signal.emit("warning", "通知缓存溢出，正在继续监听")
                        continue
                    raise OSError(error, ctypes.FormatError(error), self.root)
                if returned.value == 0:
                    continue
                self._parse_notifications(buffer.raw[: returned.value])
        except Exception as exc:
            if not self._stop_event.is_set():
                self.status_signal.emit("error", f"文件监听失败：{exc}")
        finally:
            if self._handle and os.name == "nt":
                _kernel32.CloseHandle(self._handle)
            self._handle = None
            if self._event_handle and os.name == "nt":
                _kernel32.CloseHandle(self._event_handle)
            self._event_handle = None
            self.status_signal.emit("stopped", "文件监听已停止")

    def _parse_notifications(self, data: bytes) -> None:
        actions = {
            1: "新增",
            2: "删除",
            3: "修改",
            4: "重命名（旧）",
            5: "重命名（新）",
        }
        offset = 0
        while offset + 12 <= len(data):
            next_offset = int.from_bytes(data[offset : offset + 4], "little")
            action = int.from_bytes(data[offset + 4 : offset + 8], "little")
            name_length = int.from_bytes(data[offset + 8 : offset + 12], "little")
            raw_name = data[offset + 12 : offset + 12 + name_length]
            name = raw_name.decode("utf-16le", errors="replace")
            full_path = os.path.normpath(os.path.join(self.root, name))
            if any(_is_under(full_path, excluded) for excluded in self.excluded_paths):
                if next_offset == 0:
                    break
                offset += next_offset
                continue
            is_dir = os.path.isdir(full_path)
            size = 0
            try:
                if not is_dir:
                    size = os.path.getsize(full_path)
            except OSError:
                pass
            self.event_signal.emit(
                {
                    "time": _now(),
                    "timestamp": time.time(),
                    "action": actions.get(action, f"动作 {action}"),
                    "action_code": action,
                    "path": full_path,
                    "is_dir": is_dir,
                    "size": size,
                }
            )
            if next_offset == 0:
                break
            offset += next_offset


class ProcessSamplerThread(QThread):
    """Samples per-process Windows I/O counters and currently open C: files."""

    snapshot_signal = Signal(object)
    status_signal = Signal(str, str)

    def __init__(self, root: str, interval: float = 5.0, parent=None):
        super().__init__(parent)
        self.root = _normalise_path(root)
        self.interval = interval
        self._stop_event = threading.Event()
        self._previous: dict[int, tuple[int, float]] = {}
        self._totals: dict[int, int] = defaultdict(int)
        self._identity: dict[int, tuple[float, str, str]] = {}
        self._last_open_scan = 0.0
        self._open_cache: dict[int, list[str]] = {}
        self._open_cache_at: dict[int, float] = {}

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        self.status_signal.emit("sampling", "正在采集进程 I/O 计数")
        while not self._stop_event.is_set():
            started = time.monotonic()
            rows: list[dict[str, Any]] = []
            scan_open_files = started - self._last_open_scan > 4.0
            if scan_open_files:
                self._last_open_scan = started
            seen_pids: set[int] = set()
            process_by_pid: dict[int, psutil.Process] = {}
            try:
                processes = psutil.process_iter(["pid", "name"])
            except Exception as exc:
                self.status_signal.emit("error", f"进程采集失败：{exc}")
                break
            for proc in processes:
                try:
                    info = proc.info
                    pid = int(info.get("pid", 0))
                    counters = proc.io_counters()
                    write_bytes = int(getattr(counters, "write_bytes", 0) or 0)
                    now_mono = time.monotonic()
                    previous = self._previous.get(pid)
                    process_reused = bool(previous and write_bytes < previous[0])
                    if process_reused:
                        self._totals.pop(pid, None)
                        self._identity.pop(pid, None)
                        self._open_cache.pop(pid, None)
                        self._open_cache_at.pop(pid, None)
                    delta = max(0, write_bytes - previous[0]) if previous and not process_reused else 0
                    elapsed = now_mono - previous[1] if previous else self.interval
                    self._previous[pid] = (write_bytes, now_mono)
                    if delta or pid in self._totals:
                        self._totals[pid] = self._totals.get(pid, 0) + delta
                    seen_pids.add(pid)
                    process_by_pid[pid] = proc
                    name = info.get("name") or f"PID {pid}"
                    identity = self._identity.get(pid)
                    if delta > 0 or (identity and identity[1] != name):
                        try:
                            create_time = float(proc.create_time())
                        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
                            create_time = identity[0] if identity else 0.0
                        try:
                            exe = proc.exe() or ""
                        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
                            exe = identity[2] if identity else ""
                        identity = (create_time, name, exe)
                        self._identity[pid] = identity
                    open_paths = self._open_cache.get(pid, [])
                    if (delta or self._totals.get(pid, 0) or open_paths) and identity:
                        rows.append(
                            ProcessRow(
                                pid=pid,
                                name=identity[1],
                                exe=identity[2],
                                write_total=self._totals[pid],
                                write_rate=int(delta / max(elapsed, 0.001)),
                                write_delta=delta,
                                create_time=identity[0],
                                open_paths=open_paths,
                            ).as_dict()
                        )
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    continue
                except (psutil.AccessDenied, PermissionError):
                    try:
                        pid = proc.pid
                    except Exception:
                        continue
                    rows.append(
                        ProcessRow(
                            pid=pid,
                            name=f"PID {pid}",
                            exe="",
                            write_total=0,
                            write_rate=0,
                            write_delta=0,
                            create_time=0,
                            open_paths=[],
                            access_denied=True,
                        ).as_dict()
                    )
                except Exception:
                    continue
            stale = set(self._previous) - seen_pids
            for pid in stale:
                self._previous.pop(pid, None)
                self._totals.pop(pid, None)
                self._identity.pop(pid, None)
                self._open_cache.pop(pid, None)
                self._open_cache_at.pop(pid, None)
            rows.sort(key=lambda row: (row["write_rate"], row["write_total"]), reverse=True)
            candidates = [row["pid"] for row in rows if row["write_delta"] > 0][:3]
            if scan_open_files:
                candidates.extend(row["pid"] for row in rows if row["write_total"] > 0)
            candidates = set(candidates[:5])
            for pid in candidates:
                proc = process_by_pid.get(pid)
                if proc is None:
                    continue
                self._open_cache[pid] = self._get_open_paths(proc)
                self._open_cache_at[pid] = time.monotonic()
            now_mono = time.monotonic()
            for row in rows:
                pid = row["pid"]
                if now_mono - self._open_cache_at.get(pid, 0) > 10:
                    self._open_cache.pop(pid, None)
                    self._open_cache_at.pop(pid, None)
                    row["open_paths"] = []
                else:
                    row["open_paths"] = self._open_cache.get(pid, [])
            self.snapshot_signal.emit(rows)
            remaining = self.interval - (time.monotonic() - started)
            if remaining > 0:
                self._stop_event.wait(remaining)
        self.status_signal.emit("stopped", "进程采集已停止")

    def _get_open_paths(self, proc: psutil.Process) -> list[str]:
        try:
            paths = []
            for item in proc.open_files():
                path = os.path.normpath(item.path)
                if _is_under(path, self.root):
                    paths.append(path)
            return paths[:8]
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            return []


class MonitorThreads:
    """Small lifecycle helper keeping the two collectors in sync."""

    def __init__(self, root: str, event_callback, process_callback, status_callback, excluded_paths=None):
        self.root = root
        self.file_thread = FileWatcherThread(root, excluded_paths=excluded_paths)
        self.process_thread = ProcessSamplerThread(root)
        self.file_thread.event_signal.connect(event_callback)
        self.process_thread.snapshot_signal.connect(process_callback)
        self.file_thread.status_signal.connect(status_callback)
        self.process_thread.status_signal.connect(status_callback)

    def start(self) -> None:
        self.file_thread.start()
        self.process_thread.start()

    def stop(self) -> None:
        self.file_thread.stop()
        self.process_thread.stop()
        self.file_thread.wait()
        self.process_thread.wait()

