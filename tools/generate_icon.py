"""从项目 SVG 源文件生成 Windows 多尺寸图标，供本地与 CI 构建使用。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import struct

# 项目根目录：图标源文件、输出文件和运行时目录均相对于此处定位。
PROJECT_DIRECTORY = Path(__file__).resolve().parents[1]
# 构建临时目录：避免 Qt 和 Python 将临时文件写入系统临时目录。
RUNTIME_DIRECTORY = PROJECT_DIRECTORY / "runtime"
RUNTIME_DIRECTORY.mkdir(exist_ok=True)
for variableName in ("TMP", "TEMP", "TMPDIR"):
    os.environ[variableName] = str(RUNTIME_DIRECTORY)

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer


# 图标源文件：以 SVG 作为唯一设计源，避免逐尺寸手工维护。
SOURCE_ICON_PATH = PROJECT_DIRECTORY / "assets" / "app-icon.svg"
# Windows 图标输出：同时供可执行文件嵌入和 Qt 窗口加载使用。
OUTPUT_ICON_PATH = PROJECT_DIRECTORY / "assets" / "app-icon.ico"
# 图标边长：覆盖标题栏、任务栏、高 DPI 缩放和资源管理器大图标。
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
LOGGER = logging.getLogger("c_drive_watcher.icon")


def renderIconImage(renderer: QSvgRenderer, size: int) -> bytes:
    """将矢量图标渲染为指定边长的透明 PNG 数据，仅用于 ICO 内嵌图层。"""
    iconImage = QImage(size, size, QImage.Format.Format_ARGB32)
    iconImage.fill(Qt.GlobalColor.transparent)
    painter = QPainter(iconImage)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
    finally:
        painter.end()
    imageData = QByteArray()
    imageBuffer = QBuffer(imageData)
    if not imageBuffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("[ICON-BUILD-001] 无法打开图标内存缓冲区。")
    try:
        if not iconImage.save(imageBuffer, "PNG"):
            raise RuntimeError("[ICON-BUILD-002] 无法编码图标图层。")
    finally:
        imageBuffer.close()
    return bytes(imageData)


def generateIcon() -> None:
    """渲染全部尺寸并原子保存 ICO，防止构建使用不完整的图标文件。"""
    renderer = QSvgRenderer(str(SOURCE_ICON_PATH))
    if not renderer.isValid():
        raise RuntimeError(f"[ICON-BUILD-003] 无法加载 SVG 图标源文件：{SOURCE_ICON_PATH}")
    imageLayers = [renderIconImage(renderer, size) for size in ICON_SIZES]
    iconHeader = struct.pack("<HHH", 0, 1, len(imageLayers))
    directoryEntries: list[bytes] = []
    # ICO 的尺寸字段仅占一字节，256 像素必须编码为 0。
    imageOffset = len(iconHeader) + 16 * len(imageLayers)
    for size, imageData in zip(ICON_SIZES, imageLayers):
        directoryEntries.append(
            struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(imageData), imageOffset)
        )
        imageOffset += len(imageData)
    temporaryPath = OUTPUT_ICON_PATH.with_suffix(".ico.tmp")
    try:
        temporaryPath.write_bytes(iconHeader + b"".join(directoryEntries) + b"".join(imageLayers))
        temporaryPath.replace(OUTPUT_ICON_PATH)
    except OSError as error:
        raise RuntimeError(f"[ICON-BUILD-004] 无法保存 Windows 图标：{OUTPUT_ICON_PATH}") from error
    LOGGER.info("图标生成完成：%s，包含尺寸：%s", OUTPUT_ICON_PATH, ICON_SIZES)


def main() -> int:
    """初始化 Qt 图形环境并生成项目图标，失败时输出中文错误码。"""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    application = QGuiApplication([])
    try:
        generateIcon()
    except RuntimeError as error:
        LOGGER.error("%s", error)
        return 1
    finally:
        application.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
