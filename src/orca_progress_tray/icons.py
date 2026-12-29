"""Vector tray icons, three-state Orca badge and multi-size .ico generation.

Everything is drawn with QPainter from the same 64×64 vector grid, so the
icon stays sharp at 16px in the Windows tray and at 256px in the .ico.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Iterable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

from .models import TrayState

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
ICO_SIZES = (16, 32, 48, 64, 256)

STATE_COLORS = {
    TrayState.IDLE: ("#8596AD", "#64748B", "#4A5A70"),
    TrayState.RUNNING: ("#34D399", "#10B981", "#059669"),
    TrayState.STALLED: ("#FCD34D", "#F59E0B", "#D97706"),
    TrayState.LOST: ("#F87171", "#EF4444", "#B91C1C"),
}
BADGE_FILL = "#F8FAFC"
BADGE_TEXT = "#0B1220"
BADGE_OUTLINE = "#0B1220"
GLYPH_COLOR = "#FFFFFF"


def _build_glyph_paths() -> tuple[QPainterPath, QPainterPath]:
    """Return (white_orca_shape, negative_space_cutouts) on the 64px grid."""

    body = QPainterPath()
    body.moveTo(12.4, 37.6)
    body.cubicTo(15.4, 30.5, 21.2, 25.6, 27.4, 22.1)
    body.cubicTo(29.4, 16.8, 32.0, 12.4, 35.7, 9.2)
    body.cubicTo(36.8, 13.4, 38.8, 17.5, 42.3, 20.0)
    body.cubicTo(47.6, 20.2, 52.5, 23.4, 54.1, 28.4)
    body.cubicTo(54.9, 31.5, 53.2, 34.5, 51.0, 35.3)
    body.cubicTo(50.5, 37.7, 48.1, 40.4, 44.6, 42.6)
    body.cubicTo(36.2, 47.9, 25.0, 48.0, 17.5, 43.3)
    body.cubicTo(15.4, 41.8, 13.7, 39.9, 12.4, 37.6)
    body.closeSubpath()

    # Swallow tail flukes on the left.
    tail = QPainterPath()
    tail.moveTo(17.2, 36.0)
    tail.cubicTo(13.5, 33.4, 9.8, 29.8, 6.8, 25.6)
    tail.cubicTo(10.6, 29.0, 13.2, 33.0, 14.5, 37.0)
    tail.cubicTo(13.2, 41.0, 10.6, 45.0, 6.8, 48.4)
    tail.cubicTo(9.8, 44.2, 13.5, 40.8, 17.2, 39.0)
    tail.closeSubpath()

    glyph = body.united(tail).simplified()

    cutouts = QPainterPath()
    # Eye.
    cutouts.addEllipse(QPointF(44.9, 27.7), 1.95, 1.95)
    # White belly / flank patch carved out as negative space.
    belly = QPainterPath()
    belly.moveTo(26.8, 46.5)
    belly.cubicTo(35.0, 46.5, 42.8, 43.0, 48.2, 36.9)
    belly.cubicTo(47.4, 41.8, 39.3, 46.4, 29.5, 48.0)
    belly.closeSubpath()
    cutouts = cutouts.united(belly)
    return glyph, cutouts


_GLYPH: QPainterPath | None = None
_CUTOUTS: QPainterPath | None = None


def _paths() -> tuple[QPainterPath, QPainterPath]:
    global _GLYPH, _CUTOUTS
    if _GLYPH is None or _CUTOUTS is None:
        _GLYPH, _CUTOUTS = _build_glyph_paths()
    return _GLYPH, _CUTOUTS


def _rounded_rect(x: float, y: float, w: float, h: float, r: float) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(QRectF(x, y, w, h), r, r)
    return path


def _draw_tray_icon(painter: QPainter, state: TrayState, count: int) -> None:
    colors = STATE_COLORS.get(state, STATE_COLORS[TrayState.IDLE])
    light, base, dark = colors

    # Soft drop shadow so the squircle separates from light and dark taskbars.
    shadow = _rounded_rect(4.6, 5.8, 55.2, 55.2, 15.5)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(2, 6, 23, 60))
    painter.drawPath(shadow)

    # Squircle background.
    squircle = _rounded_rect(4.0, 4.0, 55.4, 55.4, 15.2)
    gradient = QLinearGradient(10, 4, 52, 60)
    gradient.setColorAt(0.0, QColor(light))
    gradient.setColorAt(0.48, QColor(base))
    gradient.setColorAt(1.0, QColor(dark))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawPath(squircle)

    # Subtle glossy highlight across the top edge.
    highlight = QLinearGradient(0, 4, 0, 34)
    highlight.setColorAt(0.0, QColor(255, 255, 255, 46))
    highlight.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.save()
    painter.setClipPath(squircle)
    painter.setBrush(highlight)
    painter.drawRect(QRectF(4, 4, 56, 32))
    painter.restore()

    # Inner rim.
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255, 255, 255, 60), 1.0))
    painter.drawPath(_rounded_rect(4.65, 4.65, 54.1, 54.1, 14.7))

    # Orca glyph with negative-space cutouts.
    glyph, cutouts = _paths()
    whale = glyph.subtracted(cutouts).simplified()

    painter.save()
    painter.translate(0.0, 0.65)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(3, 7, 18, 46))
    painter.drawPath(whale)
    painter.restore()

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(GLYPH_COLOR))
    painter.drawPath(whale)

    # Optional bottom-right running-count badge.
    if count > 0:
        label = str(count) if count <= 9 else "9+"
        cx, cy, radius = 48.3, 48.3, 13.8
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(2, 6, 23, 80))
        painter.drawEllipse(QPointF(cx, cy + 0.8), radius + 1.2, radius + 1.2)
        painter.setBrush(QColor(BADGE_FILL))
        painter.setPen(QPen(QColor(BADGE_OUTLINE), 2.0))
        painter.drawEllipse(QPointF(cx, cy), radius, radius)

        font = QFont("Segoe UI", -1)
        font.setBold(True)
        font.setPixelSize(17 if len(label) == 1 else 13)
        painter.setFont(font)
        painter.setPen(QColor(BADGE_TEXT))
        metrics = QFontMetricsF(font)
        text_rect = QRectF(cx - radius, cy - radius - 0.2, radius * 2, radius * 2)
        painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignCenter), label)


def render_icon_image(state: TrayState, count: int = 0, size: int = 64) -> QImage:
    """Render one RGBA tray icon at *size* pixels using the vector grid."""

    size = max(8, int(size))
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    scale = size / 64.0
    painter.scale(scale, scale)
    _draw_tray_icon(painter, state, max(0, int(count)))
    painter.end()
    return image


def icon_pixmap(state: TrayState, count: int = 0, size: int = 64) -> QPixmap:
    return QPixmap.fromImage(render_icon_image(state, count, size))


def make_tray_icon(state: TrayState, count: int = 0, sizes: Iterable[int] = ICON_SIZES) -> QIcon:
    """Build a multi-resolution QIcon with crisp frames for every tray size."""

    icon = QIcon()
    seen: set[int] = set()
    for size in sizes:
        if size in seen:
            continue
        seen.add(size)
        icon.addPixmap(icon_pixmap(state, count, size))
    return icon


def generate_ico(
    path: Path | str,
    sizes: Iterable[int] = ICO_SIZES,
    state: TrayState = TrayState.RUNNING,
    count: int = 0,
) -> Path:
    """Generate the application icon (16/32/48/64/256) as a multi-size ICO."""

    from PIL import Image

    size_list = sorted({int(s) for s in sizes})
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    base_size = max(size_list)
    image = render_icon_image(state, count, base_size)
    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = image.constBits()
    raw = bytes(ptr[: image.width() * image.height() * 4])
    pil = Image.frombytes("RGBA", (image.width(), image.height()), raw)
    pil.save(target, format="ICO", sizes=[(s, s) for s in size_list])
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the Orca progress tray .ico asset.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    generate_ico(args.output)
    print(f"generated {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
