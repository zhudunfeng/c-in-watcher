# 已归档计划

- [Windows 桌面版构建](2026-12-04-desktop-build.md)：增加手动触发的 Windows PyInstaller 构建与 artifact 上传；隔离 PATH 避免收集不兼容 ICU，并在上传前启动验证冻结 GUI 和 exe 同级数据目录。
- [记录瘦身与自动清理](2026-12-04-record-cleanup.md)：增加按天数保留、定时自动清理、手动清理、数据库压缩和清理结果反馈。
- [应用图标与桌面构建集成](2026-12-09-application-icon.md)：创作 SVG 图标与多尺寸 ICO，接入 Qt 窗口、Windows 任务栏和可执行文件，并统一手动 CI 与本地 PyInstaller 构建配置。
