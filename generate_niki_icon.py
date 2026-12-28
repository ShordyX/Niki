"""Programmatically generate Niki's modern app icon (.png and multi-size .ico).

Uses PyQt6 QPainter (high-resolution antialiasing, zero external downloads).
Writes a Windows-compatible ICO with 16, 24, 32, 48, 64, 128, and 256 px entries
(256px stored as PNG for crisp Windows 10/11 scaling).
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def render_niki_icon(size: int) -> QImage:
    """Render Niki's squircle music emblem at an exact pixel resolution."""
    # Supersample small icons for razor-sharp edges
    ss = max(size, 512) if size < 256 else 512
    img = QImage(ss, ss, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)

    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    s = float(ss)
    pad = s * 0.045
    box = QRectF(pad, pad, s - pad * 2.0, s - pad * 2.0)
    radius = box.width() * 0.24

    # Soft squircle clip
    squircle = QPainterPath()
    squircle.addRoundedRect(box, radius, radius)
    p.save()
    p.setClipPath(squircle)

    # Rich dark base + vibrant diagonal indigo -> violet -> magenta -> electric coral gradient
    bg = QLinearGradient(box.left(), box.top(), box.right(), box.bottom())
    bg.setColorAt(0.00, QColor("#1E1B4B"))
    bg.setColorAt(0.32, QColor("#5B21B6"))
    bg.setColorAt(0.68, QColor("#C026D3"))
    bg.setColorAt(1.00, QColor("#FB7185"))
    p.fillRect(box, bg)

    # Luminous cyan-blue ambient glow top-left
    glow_tl = QRadialGradient(QPointF(s * 0.22, s * 0.20), s * 0.56)
    glow_tl.setColorAt(0.0, QColor(56, 189, 248, 170))
    glow_tl.setColorAt(0.55, QColor(99, 102, 241, 70))
    glow_tl.setColorAt(1.0, QColor(99, 102, 241, 0))
    p.fillRect(box, glow_tl)

    # Subtle warm highlight bottom-right
    glow_br = QRadialGradient(QPointF(s * 0.84, s * 0.82), s * 0.48)
    glow_br.setColorAt(0.0, QColor(251, 146, 60, 140))
    glow_br.setColorAt(1.0, QColor(251, 146, 60, 0))
    p.fillRect(box, glow_br)

    # Subtle concentric sonic ring behind emblem
    if size >= 24:
        ring_pen = QPen(QColor(255, 255, 255, 42), s * 0.014)
        p.setPen(ring_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QRectF(s * 0.14, s * 0.14, s * 0.72, s * 0.72))

    # Top inner glass sheen
    sheen = QLinearGradient(0.0, box.top(), 0.0, box.center().y())
    sheen.setColorAt(0.0, QColor(255, 255, 255, 68))
    sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(sheen)
    p.drawRoundedRect(
        QRectF(box.left() + s * 0.015, box.top() + s * 0.015, box.width() - s * 0.03, box.height() * 0.48),
        radius * 0.92,
        radius * 0.92,
    )

    p.restore()

    # Crisp subtle rim stroke
    rim_grad = QLinearGradient(box.left(), box.top(), box.right(), box.bottom())
    rim_grad.setColorAt(0.0, QColor(255, 255, 255, 115))
    rim_grad.setColorAt(0.5, QColor(255, 255, 255, 28))
    rim_grad.setColorAt(1.0, QColor(255, 255, 255, 68))
    p.setPen(QPen(rim_grad, max(2.0, s * 0.012)))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(squircle)

    # Center emblem: soft shadow + clean modern music note fused with equalizer bars
    def _draw_emblem(offset_y: float, fill: QColor) -> None:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fill)

        # Left equalizer wave bars (giving unmistakable rhythm/play identity)
        bar_w = s * 0.068
        bar_r = bar_w * 0.5
        bars = [
            (0.225, 0.44, 0.21),
            (0.320, 0.34, 0.37),
        ]
        for bx, by, bh in bars:
            p.drawRoundedRect(
                QRectF(s * bx, s * by + offset_y, bar_w, s * bh),
                bar_r,
                bar_r,
            )

        # Stylized double-energy music note / right stem + sleek angled flag
        stem_w = s * 0.072
        stem_x = s * 0.555
        stem_top = s * 0.225 + offset_y
        stem_h = s * 0.445
        p.drawRoundedRect(QRectF(stem_x, stem_top, stem_w, stem_h), stem_w * 0.5, stem_w * 0.5)

        # Curved sweeping top flag (playful aerodynamic silhouette)
        flag = QPainterPath()
        fx = stem_x + stem_w * 0.35
        fy = stem_top
        flag.moveTo(fx, fy)
        flag.cubicTo(
            s * 0.72, fy - s * 0.015,
            s * 0.815, fy + s * 0.085,
            s * 0.785, fy + s * 0.215,
        )
        flag.cubicTo(
            s * 0.745, fy + s * 0.145,
            s * 0.685, fy + s * 0.115,
            fx, fy + s * 0.115,
        )
        flag.closeSubpath()
        p.drawPath(flag)

        # Tilted rounded note head (classic Spotify/Apple Music clarity at 16px)
        p.save()
        head_cx = s * 0.515
        head_cy = s * 0.675 + offset_y
        p.translate(head_cx, head_cy)
        p.rotate(-18.0)
        head_w = s * 0.235
        head_h = s * 0.175
        p.drawEllipse(QRectF(-head_w * 0.5, -head_h * 0.5, head_w, head_h))
        p.restore()

    # Subtle drop shadow
    _draw_emblem(s * 0.024, QColor(15, 10, 40, 88))
    # Crisp white foreground mark
    _draw_emblem(0.0, QColor(255, 255, 255, 252))

    p.end()

    if size != ss:
        return img.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    return img


def _image_to_png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


def write_ico(images: list[tuple[int, bytes]], out_path: Path) -> None:
    """Write a standard Windows ICO file with PNG-encoded frames (Vista/Win7/10/11)."""
    count = len(images)
    header = struct.pack("<HHH", 0, 1, count)
    entries = bytearray()
    payload = bytearray()
    offset = 6 + 16 * count
    for sz, png_bytes in images:
        w = 0 if sz >= 256 else sz
        h = 0 if sz >= 256 else sz
        entries += struct.pack(
            "<BBBBHHII",
            w,
            h,
            0,  # color count
            0,  # reserved
            1,  # color planes
            32,  # bits per pixel
            len(png_bytes),
            offset,
        )
        payload += png_bytes
        offset += len(png_bytes)
    out_path.write_bytes(bytes(header) + bytes(entries) + bytes(payload))


def generate_assets(out_dir: Path = ASSETS_DIR) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    app = QGuiApplication.instance()
    owns_app = app is None
    if owns_app:
        # Offscreen-safe icon generation
        app = QGuiApplication(["generate_niki_icon", "-platform", "offscreen"])

    frames: list[tuple[int, bytes]] = []
    png_256_bytes = b""
    for sz in ICO_SIZES:
        img = render_niki_icon(sz)
        data = _image_to_png_bytes(img)
        frames.append((sz, data))
        if sz == 256:
            png_256_bytes = data

    png_path = out_dir / "niki.png"
    ico_path = out_dir / "niki.ico"
    png_path.write_bytes(png_256_bytes)
    write_ico(frames, ico_path)
    print(f"[Niki] Generated {png_path} ({len(png_256_bytes)} bytes) and {ico_path} ({ico_path.stat().st_size} bytes)")
    return ico_path, png_path


if __name__ == "__main__":
    generate_assets()
    sys.exit(0)
