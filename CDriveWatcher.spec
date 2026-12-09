# -*- mode: python ; coding: utf-8 -*-
"""统一桌面构建配置，嵌入 Windows 图标并携带 Qt 运行时图标资源。"""

from pathlib import Path

# SPECPATH 是 PyInstaller 注入的配置路径，保证脚本不依赖命令执行目录。
projectDirectory = Path(SPECPATH)
# ICO 同时作为 exe 资源和 Qt 窗口运行时资源。
iconPath = projectDirectory / 'assets' / 'app-icon.ico'


applicationAnalysis = Analysis(
    [str(projectDirectory / 'app.py')],  # Qt 桌面程序入口。
    pathex=[str(projectDirectory)],  # 项目模块的导入目录。
    datas=[(str(iconPath), 'assets')],  # 冻结包中供 Qt 加载的窗口图标。
)
pythonArchive = PYZ(applicationAnalysis.pure)

executable = EXE(
    pythonArchive,
    applicationAnalysis.scripts,
    [],
    exclude_binaries=True,  # 使用目录版，动态库由 COLLECT 收集。
    name='CDriveWatcher',  # Windows 可执行文件名称。
    console=False,  # 桌面程序不显示控制台窗口。
    icon=str(iconPath),  # 嵌入 exe 文件的多尺寸图标资源。
)
distribution = COLLECT(
    executable,
    applicationAnalysis.binaries,
    applicationAnalysis.datas,
    name='CDriveWatcher',  # 可分发的完整桌面应用目录。
)
