"""Project-local SQLite persistence and CSV export."""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime
from pathlib import Path


class MonitorStore:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "watcher.sqlite3"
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
        return int(self.db.execute("SELECT COUNT(*) FROM file_events").fetchone()[0])

    def process_total_bytes(self) -> int:
        return int(self.db.execute("SELECT COALESCE(SUM(total_bytes), 0) FROM process_writes").fetchone()[0])

    def top_processes(self, limit: int = 8) -> list[tuple[str, int]]:
        return self.db.execute(
            "SELECT name, SUM(total_bytes) AS amount FROM process_writes GROUP BY name ORDER BY amount DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def export_csv(self, export_dir: Path) -> Path:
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

    def close(self) -> None:
        self.db.close()

