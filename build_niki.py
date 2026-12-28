"""Reproducible build script for Niki.exe (Windows 10/11/LTSC portable onefile)."""

from __future__ import annotations

import importlib.util
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
LOGO_DIR = ROOT / "recursos" / "logo"
LOGO_PNG = LOGO_DIR / "Niki.png"
LOGO_ICO = LOGO_DIR / "Niki.ico"
ICO_FILE = ASSETS / "niki.ico"
PNG_FILE = ASSETS / "niki.png"
SPEC_FILE = ROOT / "niki.spec"
DIST_EXE = ROOT / "dist" / "Niki.exe"

REQUIRED_MODULES = (
    ("PyQt6", "PyQt6"),
    ("av", "av"),
    ("yt_dlp", "yt-dlp[default]"),
    ("yt_dlp_ejs", "yt-dlp-ejs"),
    ("curl_cffi", "curl_cffi"),
    ("vlc", "python-vlc"),
    ("imageio_ffmpeg", "imageio-ffmpeg"),
    ("certifi", "certifi"),
    ("mutagen", "mutagen"),
    ("PyInstaller", "pyinstaller"),
)


def check_and_install_deps() -> None:
    arch = struct.calcsize("P") * 8
    print(f"[Build] Python: {sys.executable} ({sys.version.split()[0]}, {arch}-bit)")
    if arch != 64:
        print("[Build] WARNING: 64-bit Python is strongly recommended for Windows 10/11 LTSC.")

    missing_pkgs: list[str] = []
    for mod, pkg in REQUIRED_MODULES:
        try:
            spec = importlib.util.find_spec(mod)
        except (ImportError, ModuleNotFoundError):
            spec = None
        if spec is None:
            missing_pkgs.append(pkg)

    if missing_pkgs:
        print(f"[Build] Installing missing packages: {', '.join(missing_pkgs)}")
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--upgrade", *missing_pkgs]
        )


def _find_source_logo_png() -> Path | None:
    for name in ("Niki.png", "niki.png"):
        cand = LOGO_DIR / name
        if cand.is_file():
            return cand
    if LOGO_DIR.is_dir():
        pngs = sorted(p for p in LOGO_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".png")
        if pngs:
            return pngs[0]
    return None


def _build_ico_from_png(src_png: Path, dst_ico: Path) -> bool:
    try:
        from PyQt6.QtCore import QBuffer, QIODevice, Qt
        from PyQt6.QtGui import QColor, QImage, QPainter

        raw = QImage(str(src_png))
        if raw.isNull():
            return False

        sizes = (16, 24, 32, 48, 64, 128, 256)
        blobs: list[tuple[int, bytes]] = []
        for sz in sizes:
            canvas = QImage(sz, sz, QImage.Format.Format_ARGB32)
            canvas.fill(QColor(0, 0, 0, 0))
            scaled = raw.scaled(
                sz,
                sz,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            painter = QPainter(canvas)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            ox = (sz - scaled.width()) // 2
            oy = (sz - scaled.height()) // 2
            painter.drawImage(ox, oy, scaled)
            painter.end()

            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            if not canvas.save(buf, "PNG"):
                buf.close()
                return False
            blobs.append((sz, bytes(buf.data())))
            buf.close()

        header = struct.pack("<HHH", 0, 1, len(blobs))
        offset = 6 + (16 * len(blobs))
        entries = bytearray()
        payload = bytearray()
        for sz, png_bytes in blobs:
            dim = 0 if sz >= 256 else sz
            entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset)
            payload += png_bytes
            offset += len(png_bytes)

        dst_ico.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst_ico.with_name(f".{dst_ico.name}.tmp")
        tmp.write_bytes(header + bytes(entries) + bytes(payload))
        tmp.replace(dst_ico)
        return dst_ico.is_file() and dst_ico.stat().st_size > 100
    except Exception as exc:
        print(f"[Build] WARNING: Could not build ICO from {src_png}: {exc}")
        return False


def ensure_icon() -> None:
    src_logo = _find_source_logo_png()
    if src_logo is not None:
        need_build = not LOGO_ICO.is_file()
        if not need_build:
            try:
                need_build = src_logo.stat().st_mtime > LOGO_ICO.stat().st_mtime
            except OSError:
                need_build = True
        if need_build:
            print(f"[Build] Generating multi-size ICO from {src_logo}...")
            if _build_ico_from_png(src_logo, LOGO_ICO):
                print(f"[Build] OK: {LOGO_ICO}")
        else:
            print(f"[Build] Using existing logo ICO: {LOGO_ICO}")
        return

    if ICO_FILE.is_file() and PNG_FILE.is_file():
        print(f"[Build] Using existing icons: {ICO_FILE}, {PNG_FILE}")
        return
    print("[Build] Generating Niki icon assets...")
    subprocess.check_call([sys.executable, str(ROOT / "generate_niki_icon.py")])


def clean_build_dirs() -> None:
    if DIST_EXE.is_file():
        try:
            DIST_EXE.unlink()
        except OSError as exc:
            raise RuntimeError(
                f"No se pudo eliminar {DIST_EXE}. Cierra Niki.exe si está en ejecución."
            ) from exc
    for folder in (ROOT / "build", ROOT / "dist"):
        if folder.is_dir():
            print(f"[Build] Cleaning {folder}...")
            shutil.rmtree(folder, ignore_errors=True)


def run_pyinstaller() -> None:
    print(f"[Build] Running PyInstaller with {SPEC_FILE.name}...")
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        str(SPEC_FILE),
    ]
    subprocess.check_call(cmd, cwd=str(ROOT))


def verify_exe() -> None:
    if not DIST_EXE.is_file():
        raise FileNotFoundError(f"Expected output not found: {DIST_EXE}")
    size_bytes = DIST_EXE.stat().st_size
    size_mb = size_bytes / (1024 * 1024)
    print(f"[Build] OK: {DIST_EXE} ({size_mb:.2f} MB / {size_bytes:,} bytes)")
    if size_mb < 25.0:
        print("[Build] WARNING: EXE size looks too small; verify PyQt6/yt-dlp bundling.")
    elif size_mb > 220.0:
        print("[Build] WARNING: EXE size is large; check if unused DLLs slipped in.")

    # Verify embedded PE icon resource using pefile if available
    try:
        import pefile

        pe = pefile.PE(str(DIST_EXE))
        has_icon = False
        if hasattr(pe, "DIRECTORY_ENTRY_RESOURCE"):
            for entry in pe.DIRECTORY_ENTRY_RESOURCE.entries:
                if entry.id in (3, 14):  # RT_ICON / RT_GROUP_ICON
                    has_icon = True
                    break
        pe.close()
        print(f"[Build] Embedded PE icon present: {has_icon}")
    except Exception as exc:
        print(f"[Build] Skipping PE icon inspection ({exc})")


def main() -> int:
    check_and_install_deps()
    ensure_icon()
    clean_build_dirs()
    run_pyinstaller()
    verify_exe()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
