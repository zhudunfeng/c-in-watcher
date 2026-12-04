# Windows 桌面版构建

## 目标

通过 GitHub Actions 手动构建可分发的 Windows 桌面程序，并确保打包运行后的数据库、导出文件和运行时临时文件保存在程序目录下。

## 需求

- 保留现有 PySide6 桌面界面。
- GitHub Actions 仅允许通过 `workflow_dispatch` 手动触发。
- 使用 Windows runner 和 PyInstaller 构建目录版程序，并上传为 Actions artifact。
- 构建时隔离宿主机 PATH，避免将不兼容的外部 Qt/ICU DLL 收集进发行包。
- 在 artifact 上传前启动冻结程序并检查运行时目录，捕获 QtCore 或 Python DLL 加载错误。
- 打包程序将 `data/`、`exports/` 和 `runtime/` 放在 exe 同级目录。
- 在 README 中记录构建、下载和运行步骤。

## 验收

- 工作流仅声明手动触发事件。
- 工作流构建 `CDriveWatcher.exe` 并上传包含运行依赖的目录。
- Python 编译检查和打包后 GUI 启动检查通过，且 `data/`、`runtime/` 位于 exe 同级目录。

## 故障定位

PyInstaller 曾从构建机 PATH 中的 Poppler 目录收集 `icuuc.dll`。该 ICU DLL 不导出 Qt6Core 所需的未版本化符号，导致冻结程序在导入 `PySide6.QtCore` 时返回 WinError 127。隔离构建 PATH 后，PyInstaller 不再收集这份冲突 DLL，GUI 冻结包在本机通过启动检查。移除先前复制 VC 运行库的步骤；它不能修复 ICU 导出符号不匹配。
