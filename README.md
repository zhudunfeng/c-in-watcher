# C 盘写入监控

Windows 桌面工具，用于观察目录变更事件、进程级 I/O 写入计数，以及进程当前打开的 C 盘文件。

## 运行

需要 Windows 10/11 和 Python 3.10 或更新版本。首次运行时在项目目录执行：

```powershell
python -m pip install -r requirements.txt
python app.py
```

如需读取更多系统进程的可执行文件路径和打开文件信息，可用“以管理员身份运行”打开终端后启动。程序会默认监听 `C:\`，也可以选择更小的目录以减少事件量。

## 桌面版构建

GitHub Actions 工作流只配置了手动触发，不会在推送或创建 Pull Request 时自动运行。在仓库的 **Actions** 页面选择 **Build Windows desktop**，点击 **Run workflow**。完成后下载 `CDriveWatcher-windows-*` artifact 并完整解压，保持 `CDriveWatcher.exe` 与 `_internal/` 目录处于同一目录，再运行 exe；不要从 PyInstaller 的 `build/` 工作目录运行。目标电脑无需单独安装 Python。

打包版首次启动会在 `CDriveWatcher.exe` 所在目录创建 `data/`、`exports/` 和 `runtime/`，数据库、导出文件及运行时临时文件均保存在这些目录中。请将程序放在有写入权限的位置。

## 统计口径

- 文件系统事件来自 Windows 目录变更通知，记录事件时间、动作、路径和事件发生时可读取到的当前文件大小。Windows 目录通知不提供单次写入的字节数。
- 进程写入速率和本次监控写入量来自系统进程 I/O 计数，默认约每 5 秒采样，统计该进程写入的所有目标位置，不等于只写入 C 盘的字节数。
- “可能关联进程”按高写入进程当前抽样到的打开路径匹配，只是排查线索，不能证明该进程产生了某条文件事件。标准 Windows 目录通知不包含写入者 PID，因此工具不会将文件事件强行归因给某个程序。
- 进程级累计写入只统计程序运行期间观察到的增量；历史页按 PID 和进程创建时间累计保存。

## 项目内数据

- `data/watcher.sqlite3`：文件事件和进程写入统计。
- `exports/`：导出的 CSV 文件事件记录。
- `runtime/`：Python 和 Qt 运行时临时目录。

以上目录均位于项目目录内。程序生成的文件、临时文件不会写入系统临时目录。
