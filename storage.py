"""项目内 SQLite 持久化、历史记录清理和 CSV 导出。"""

from __future__ import annotations

import csv
import json
import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any


LOGGER = logging.getLogger("c_drive_watcher.storage")


class StorageOperationError(RuntimeError):
    """表示存储层操作失败，并为每类异常提供唯一错误码。"""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(f"[{error_code}] {message}")
        self.error_code = error_code
        self.message = message


class MonitorStore:
    """管理监控记录、清理配置和导出文件。"""

    def __init__(self, data_dir: Path) -> None:
        """初始化项目内数据库，并创建所需的数据表和索引。"""
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self.path = data_dir / "watcher.sqlite3"
        self.settings_path = data_dir / "cleanup_settings.json"
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS file_events (
                id INTEGER PRIMARY KEY,
                timestamp REAL NOT NULL,
                time_text TEXT NOT NULL,
                action TEXT NOT NULL,
                path TEXT NOT NULL,
                is_dir INTEGER NOT NULL,
                current_size INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_file_events_timestamp ON file_events(timestamp);
            CREATE INDEX IF NOT EXISTS idx_file_events_path ON file_events(path);
            CREATE TABLE IF NOT EXISTS process_writes (
                pid INTEGER NOT NULL,
                create_time REAL NOT NULL,
                name TEXT NOT NULL,
                exe TEXT NOT NULL,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                last_seen REAL NOT NULL,
                PRIMARY KEY (pid, create_time)
            );
            """
        )
        self.db.commit()

    def save_file_events(self, events: list[dict]) -> None:
        """批量保存文件系统事件。"""
        if not events:
            return
        self.db.executemany(
            """INSERT INTO file_events
               (timestamp, time_text, action, path, is_dir, current_size)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                (
                    event["timestamp"],
                    datetime.fromtimestamp(event["timestamp"]).strftime("%Y-%m-%d %H:%M:%S"),
                    event["action"],
                    event["path"],
                    int(event["is_dir"]),
                    event["size"],
                )
                for event in events
            ],
        )
        self.db.commit()

    def save_process_rows(self, rows: list[dict]) -> None:
        """保存进程写入增量，并按进程身份累计写入量。"""
        now = datetime.now().timestamp()
        updates = [
            (row["pid"], row["create_time"], row["name"], row["exe"], row["write_delta"], now)
            for row in rows
            if row["write_delta"] > 0
        ]
        if not updates:
            return
        self.db.executemany(
            """INSERT INTO process_writes (pid, create_time, name, exe, total_bytes, last_seen)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(pid, create_time) DO UPDATE SET
                   name=excluded.name,
                   exe=excluded.exe,
                   total_bytes=process_writes.total_bytes + excluded.total_bytes,
                   last_seen=excluded.last_seen""",
            updates,
        )
        self.db.commit()

    def file_event_count(self) -> int:
        """返回当前保存的文件事件数量。"""
        return int(self.db.execute("SELECT COUNT(*) FROM file_events").fetchone()[0])

    def process_total_bytes(self) -> int:
        """返回所有历史进程的累计写入字节数。"""
        return int(self.db.execute("SELECT COALESCE(SUM(total_bytes), 0) FROM process_writes").fetchone()[0])

    def top_processes(self, limit: int = 8) -> list[tuple[str, int]]:
        """按累计写入量返回前若干个进程。"""
        return self.db.execute(
            "SELECT name, SUM(total_bytes) AS amount FROM process_writes GROUP BY name ORDER BY amount DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def export_csv(self, export_dir: Path) -> Path:
        """将文件事件导出为项目目录中的 UTF-8 CSV 文件。"""
        export_dir.mkdir(parents=True, exist_ok=True)
        output = export_dir / f"file-events-{datetime.now():%Y%m%d-%H%M%S}.csv"
        with output.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["时间", "动作", "路径", "类型", "当前文件大小（字节）"])
            writer.writerows(
                self.db.execute(
                    "SELECT time_text, action, path, CASE is_dir WHEN 1 THEN '目录' ELSE '文件' END, current_size "
                    "FROM file_events ORDER BY id"
                )
            )
        return output

    def load_cleanup_settings(self) -> dict[str, Any]:
        """读取记录瘦身配置，文件不存在或内容损坏时返回默认配置。"""
        defaults: dict[str, Any] = {
            "enabled": True,  # 是否启用自动清理。
            "interval_hours": 24,  # 自动清理检查间隔，单位为小时。
            "retention_days": 30,  # 历史记录保留天数。
            "last_cleanup_at": 0.0,  # 最近一次清理的 Unix 时间戳。
        }
        if not self.settings_path.exists():
            return defaults
        try:
            with self.settings_path.open("r", encoding="utf-8") as stream:
                loaded = json.load(stream)
            if not isinstance(loaded, dict):
                raise ValueError("配置根节点不是对象")
            settings = defaults | loaded
            settings["enabled"] = bool(settings["enabled"])
            settings["interval_hours"] = min(720, max(1, int(settings["interval_hours"])))
            settings["retention_days"] = min(3650, max(1, int(settings["retention_days"])))
            settings["last_cleanup_at"] = max(0.0, float(settings["last_cleanup_at"]))
            return settings
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            LOGGER.error("[CONFIG-001] 读取记录瘦身配置失败，将使用默认配置：%s", exc)
            return defaults

    def save_cleanup_settings(self, settings: dict[str, Any]) -> None:
        """校验并保存记录瘦身配置到项目数据目录。"""
        try:
            normalized = {
                "enabled": bool(settings.get("enabled", True)),
                "interval_hours": min(720, max(1, int(settings.get("interval_hours", 24)))),
                "retention_days": min(3650, max(1, int(settings.get("retention_days", 30)))),
                "last_cleanup_at": max(0.0, float(settings.get("last_cleanup_at", 0.0))),
            }
            temporary_path = self.settings_path.with_suffix(".json.tmp")
            with temporary_path.open("w", encoding="utf-8") as stream:
                json.dump(normalized, stream, ensure_ascii=False, indent=2)
            temporary_path.replace(self.settings_path)
        except (OSError, ValueError, TypeError) as exc:
            raise StorageOperationError("CONFIG-002", f"保存记录瘦身配置失败：{exc}") from exc

    def cleanup_records(self, retention_days: int, now_timestamp: float | None = None) -> dict[str, int | float]:
        """删除早于保留期限的文件事件和进程统计，并压缩 SQLite 文件。"""
        try:
            days = min(3650, max(1, int(retention_days)))
        except (TypeError, ValueError) as exc:
            raise StorageOperationError("CLEANUP-001", f"保留天数无效：{retention_days}") from exc
        try:
            current_timestamp = time.time() if now_timestamp is None else float(now_timestamp)
        except (TypeError, ValueError) as exc:
            raise StorageOperationError("CLEANUP-004", f"清理时间参数无效：{now_timestamp}") from exc
        cutoff_timestamp = current_timestamp - days * 24 * 60 * 60
        try:
            database_size_before = self.path.stat().st_size if self.path.exists() else 0
            self.db.execute("BEGIN")
            file_cursor = self.db.execute("DELETE FROM file_events WHERE timestamp < ?", (cutoff_timestamp,))
            process_cursor = self.db.execute("DELETE FROM process_writes WHERE last_seen < ?", (cutoff_timestamp,))
            deleted_file_events = int(file_cursor.rowcount)
            deleted_process_rows = int(process_cursor.rowcount)
            self.db.commit()
            # VACUUM 会回收删除记录占用的空间，执行前已提交删除事务，避免长事务锁表。
            if deleted_file_events or deleted_process_rows:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.db.execute("VACUUM")
            database_size_after = self.path.stat().st_size if self.path.exists() else 0
            result: dict[str, int | float] = {
                "deleted_file_events": deleted_file_events,
                "deleted_process_rows": deleted_process_rows,
                "database_size_before": database_size_before,
                "database_size_after": database_size_after,
                "freed_bytes": max(0, database_size_before - database_size_after),
                "cutoff_timestamp": cutoff_timestamp,
            }
            LOGGER.info(
                "[CLEANUP-OK] 记录瘦身完成：文件事件删除 %d 条，进程统计删除 %d 条，释放 %d 字节",
                deleted_file_events,
                deleted_process_rows,
                result["freed_bytes"],
            )
            return result
        except sqlite3.Error as exc:
            try:
                self.db.rollback()
            except sqlite3.Error:
                pass
            raise StorageOperationError("CLEANUP-002", f"清理历史记录失败：{exc}") from exc
        except OSError as exc:
            raise StorageOperationError("CLEANUP-003", f"读取数据库文件大小失败：{exc}") from exc

    def close(self) -> None:
        """关闭数据库连接。"""
        self.db.close()

